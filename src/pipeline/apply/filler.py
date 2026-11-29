"""Fill a job application form in a real (headless) browser.

How it works:
  1. Open the job's application page (Greenhouse, Lever or Ashby).
  2. A script in the page lists every question with the text a person sees
     next to it — not internal field names, which differ per site and change.
  3. answers.py picks the answer from your saved details.
  4. Each control is filled the way a person would: type, choose a dropdown
     option, click a radio / Yes-No button, attach the resume.
  5. Practice mode: full-page screenshot + report, and it never submits.
  6. Submit mode (only when every required question is answered and you
     said yes): clicks Submit and waits for the site's confirmation. A
     CAPTCHA or emailed code is handed to you in the open browser — never
     worked around.

Anything it can't answer, plus every legal consent box, is listed under
"needs your attention" instead of being guessed.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from pipeline.apply.answers import RESUME, answer_for, is_consent, pick_option

# Shared by the scripts below: what a person would read as each control's
# question, whether it's visible, and what to leave alone.
_HELPERS_JS = r"""
  const txt = s => (s || '').replace(/\s+/g, ' ').trim();
  const visible = el => {
    if (el.type === 'file') return true;           // file inputs are often hidden behind a button
    // Hidden "shadow" inputs that dropdown widgets keep for form validation
    // (Greenhouse's react-select) would otherwise count every question twice
    if (el.closest('[aria-hidden="true"]')) return false;
    const r = el.getBoundingClientRect(), st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    if (parseFloat(st.opacity) === 0 && el.getAttribute('role') !== 'combobox') return false;
    if (el.tabIndex === -1 && r.width <= 2 && r.height <= 2) return false;
    return r.width > 0 || r.height > 0;
  };
  // Button captions that say what to DO, not what the question is
  // (Greenhouse labels its resume file input "Attach")
  const GENERIC = /^(attach|upload|browse|choose( a)? file|select( a)? file|drop files?( here)?|enter manually|add file)\s*$/i;
  const labelOf = el => {
    const own = labelOfRaw(el);
    if (!GENERIC.test(own)) return own;
    // The real question sits on the surrounding group / fieldset
    const grp = el.closest('[role="group"][aria-labelledby], [role="group"][aria-label], fieldset');
    if (grp) {
      if (grp.getAttribute('aria-labelledby')) {
        const t = grp.getAttribute('aria-labelledby').split(/\s+/)
          .map(id => document.getElementById(id)?.innerText || '').join(' ');
        if (txt(t)) return txt(t);
      }
      if (grp.getAttribute('aria-label')) return txt(grp.getAttribute('aria-label'));
      const lg = grp.querySelector('legend');
      if (lg && txt(lg.innerText)) return txt(lg.innerText);
    }
    let c = el.parentElement;
    for (let i = 0; i < 6 && c; i++, c = c.parentElement) {
      const l = [...c.querySelectorAll('label, legend, [class*="label" i]')]
        .find(x => !x.contains(el) && txt(x.innerText) && !GENERIC.test(txt(x.innerText)));
      if (l) return txt(l.innerText);
    }
    return own;
  };
  const labelOfRaw = el => {
    if (el.getAttribute('aria-labelledby')) {
      const t = el.getAttribute('aria-labelledby').split(/\s+/)
        .map(id => document.getElementById(id)?.innerText || '').join(' ');
      if (txt(t)) return txt(t);
    }
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l && txt(l.innerText)) return txt(l.innerText);
    }
    if (el.getAttribute('aria-label')) return txt(el.getAttribute('aria-label'));
    const wrap = el.closest('label');
    if (wrap && txt(wrap.innerText)) return txt(wrap.innerText);
    const fs = el.closest('fieldset');
    if (fs && fs.querySelector('legend')) return txt(fs.querySelector('legend').innerText);
    if (el.type === 'checkbox' || el.type === 'radio') {
      // A bare box with its sentence beside it and no label element (Workable's
      // privacy tick): the sentence is the label, as long as the container
      // holds no other control
      for (let c = el.parentElement, i = 0; c && i < 3; c = c.parentElement, i++) {
        if (c.querySelectorAll('input, select, textarea').length > 1) break;
        const t = txt(c.innerText);
        if (t) return t.slice(0, 200);
      }
    }
    let c = el.parentElement;
    for (let i = 0; i < 5 && c; i++, c = c.parentElement) {
      const l = c.querySelector('label, legend, [class*="label" i], [class*="question" i]');
      if (l && !l.contains(el) && txt(l.innerText)) return txt(l.innerText);
    }
    return txt(el.getAttribute('placeholder') || el.name || '');
  };
  const required = (el, label) => el.required || el.getAttribute('aria-required') === 'true'
                                  || el.closest('[role="group"]')?.getAttribute('aria-required') === 'true'
                                  || /\*\s*$/.test(label) || /\(required\)/i.test(label);

  // Controls that aren't questions and are never touched:
  //  - CAPTCHA plumbing (reCAPTCHA / hCaptcha / Turnstile keep a hidden
  //    textarea in the form) — a CAPTCHA is for the human;
  //  - Ashby's "Autofill from resume" uploader, which parses a resume into
  //    the form (the real Resume question comes later).
  const CAPTCHA = /g-recaptcha-response|h-captcha-response|cf-turnstile-response|captcha/i;
  const ignored = el =>
    CAPTCHA.test((el.name || '') + ' ' + (el.id || '') + ' ' + (typeof el.className === 'string' ? el.className : ''))
    || !!el.closest('.g-recaptcha, .h-captcha, .cf-turnstile, [class*="captcha" i]')
    || (el.type === 'file' && !!el.closest('[class*="autofill" i]'));
  // Group label for a set of controls: fieldset legend, else the nearest
  // container holding all of them that has a label-like element
  const groupLabel = group => {
    const fs = group[0].closest('fieldset, [role="radiogroup"], [role="group"]');
    if (fs && group.every(g => fs.contains(g))) {
      if (fs.querySelector('legend')) return txt(fs.querySelector('legend').innerText);
      if (fs.getAttribute('aria-labelledby')) {
        const t = txt(fs.getAttribute('aria-labelledby').split(/\s+/)
          .map(id => document.getElementById(id)?.innerText || '').join(' '));
        if (t) return t;
      }
    }
    let c = group[0].parentElement;
    for (let i = 0; i < 6 && c; i++, c = c.parentElement) {
      if (group.every(g => c.contains(g))) {
        const l = [...c.querySelectorAll('legend, [class*="label" i], [class*="question" i], label')]
          .find(x => !group.some(g => x.contains(g)) && txt(x.innerText));
        if (l) return txt(l.innerText);
      }
    }
    return '';
  };

  // The checkboxes / radios that answer one question together
  const groupOf = el => {
    const sel = `input[type=${el.type}]`;
    let g = el.name ? [...document.querySelectorAll(`${sel}[name="${CSS.escape(el.name)}"]`)] : [];
    if (g.length < 2) {
      const fs = el.closest('fieldset');
      g = fs ? [...fs.querySelectorAll(sel)] : [el];
    }
    return g;
  };
"""

# Lists the form's questions. Every control gets a data-jp attribute so
# Python can find it again. Returns one entry per question.
_ENUMERATE_JS = "() => {\n" + _HELPERS_JS + r"""
  const g0req = group => group[0].closest('[role="group"]')?.getAttribute('aria-required') === 'true';
  const out = []; let n = 0;
  const tag = el => { const id = 'jp' + (n++); el.setAttribute('data-jp', id); return id; };
  const seenRadio = new Set();
  const seenBox = new Set();

  for (const el of document.querySelectorAll('input, textarea, select')) {
    const type = (el.type || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'reset', 'image', 'search'].includes(type)) continue;
    // A radio drawn as a styled [role=radio] wrapper keeps its real input hidden (Workable)
    const styledRadio = type === 'radio' && el.closest('[role="radio"]') && visible(el.closest('[role="radio"]'));
    if ((!visible(el) && !styledRadio) || el.disabled) continue;
    if (ignored(el)) continue;

    if (type === 'radio') {
      if (!el.name || seenRadio.has(el.name)) continue;
      seenRadio.add(el.name);
      const group = [...document.querySelectorAll(`input[type=radio][name="${CSS.escape(el.name)}"]`)];
      const fs = el.closest('fieldset, [role="radiogroup"]');
      let label = fs && fs.querySelector('legend') ? txt(fs.querySelector('legend').innerText) : '';
      if (!label && fs && fs.getAttribute('aria-labelledby')) {
        label = txt(fs.getAttribute('aria-labelledby').split(/\s+/)
          .map(id => document.getElementById(id)?.innerText || '').join(' '));
      }
      if (!label) {
        let c = el.parentElement;
        for (let i = 0; i < 6 && c && !label; i++, c = c.parentElement) {
          if (group.every(r => c.contains(r))) {
            const l = c.querySelector('legend, [class*="label" i], [class*="question" i], label:not(:has(input))');
            if (l) label = txt(l.innerText);
          }
        }
      }
      const optText = r => {
        const w = r.closest('[role="radio"]');
        return w && txt(w.innerText) ? txt(w.innerText) : labelOf(r);
      };
      out.push({kind: 'radio', label, required: group.some(r => r.required || r.getAttribute('aria-required') === 'true')
                                              || /\*\s*$/.test(label),
                options: group.map(r => ({id: tag(r), text: optText(r)}))});
      continue;
    }
    const label = labelOf(el);
    if (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-autocomplete')) {
      out.push({kind: 'combobox', id: tag(el), label, required: required(el, label)});
    } else if (el.tagName === 'SELECT') {
      out.push({kind: 'select', id: tag(el), label, required: required(el, label),
                options: [...el.options].map(o => txt(o.text))});
    } else if (type === 'checkbox') {
      if (seenBox.has(el)) continue;
      // Several checkboxes answering one question ("Which platforms do you use?")
      const group = groupOf(el).filter(visible);
      if (group.length >= 2) {
        group.forEach(g => seenBox.add(g));
        const gl = groupLabel(group);
        // Greenhouse marks every box in a "select all that apply" list required
        out.push({kind: 'checkboxes', label: gl,
                  required: /\*\s*$/.test(gl) || group.some(g => g.required)
                            || g0req(group),
                  options: group.map(g => ({id: tag(g), text: labelOf(g)}))});
      } else {
        out.push({kind: 'checkbox', id: tag(el), label, required: required(el, label)});
      }
    } else if (type === 'file') {
      out.push({kind: 'file', id: tag(el), label, required: required(el, label)});
    } else {
      out.push({kind: el.tagName === 'TEXTAREA' ? 'textarea' : 'text', id: tag(el), label,
                required: required(el, label), filled: !!el.value});
    }
  }

  // Yes/No button pairs (Ashby-style boolean questions)
  for (const yes of document.querySelectorAll('button')) {
    if (!/^yes$/i.test(txt(yes.innerText)) || yes.hasAttribute('data-jp')) continue;
    const box = yes.parentElement;
    const no = [...box.querySelectorAll('button')].find(b => /^no$/i.test(txt(b.innerText)));
    if (!no) continue;
    let label = '', c = box;
    for (let i = 0; i < 5 && c && !label; i++, c = c.parentElement) {
      const l = c.querySelector('label, legend, [class*="label" i], [class*="question" i]');
      if (l && !l.contains(yes)) label = txt(l.innerText);
    }
    out.push({kind: 'buttons', label, required: /\*\s*$/.test(label),
              options: [{id: tag(yes), text: 'Yes'}, {id: tag(no), text: 'No'}]});
  }
  return out;
}
"""


# The options of ONE dropdown: the list its combobox points at
# (aria-controls → react-select's "react-select-<id>-listbox"), else a
# listbox inside the same field. Reading every option on the page instead
# mixes in menus that belong to other questions. Tags each option with
# data-jp-opt so Python can click it. null = no list found for this box.
_MENU_OPTIONS_JS = "(box) => {\n" + _HELPERS_JS + r"""
  document.querySelectorAll('[data-jp-opt]').forEach(o => o.removeAttribute('data-jp-opt'));
  const ids = (box.getAttribute('aria-controls') || box.getAttribute('aria-owns') || '')
    .split(/\s+/).filter(Boolean);
  if (box.id) ids.push(`react-select-${box.id}-listbox`);
  let list = null;
  for (const id of ids) { list = document.getElementById(id); if (list) break; }
  for (let c = box.parentElement, i = 0; !list && c && i < 5; c = c.parentElement, i++)
    list = c.querySelector('[role="listbox"]');
  if (!list) return null;
  let opts = [...list.querySelectorAll('[role="option"]')];
  if (!opts.length) opts = [...list.querySelectorAll('[id*="-option-"], [class*="__option"]')];
  opts = opts.filter(o => { const r = o.getBoundingClientRect(); return r.width > 0 || r.height > 0; });
  opts.forEach((o, i) => o.setAttribute('data-jp-opt', String(i)));
  return opts.map(o => txt(o.innerText));
}
"""

# Does a dropdown now show `choice` as its answer? react-select shows it in a
# "single-value" element next to the (empty) input; simple widgets put it in
# the input itself. Stops climbing at the question's own label.
_COMBO_VALUE_JS = r"""
(box) => {
  const txt = s => (s || '').replace(/\s+/g, ' ').trim();
  if (txt(box.value)) return txt(box.value);
  const labelIds = (box.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
  const isLabel = el => el.tagName === 'LABEL' || labelIds.includes(el.id);
  for (let c = box.parentElement, i = 0; c && i < 4; c = c.parentElement, i++) {
    const sv = c.querySelector('[class*="single-value" i], [class*="singleValue"], [class*="multi-value__label" i]');
    if (sv && txt(sv.innerText)) return txt(sv.innerText);
    if ([...c.querySelectorAll('label, [id]')].some(isLabel)) break;
  }
  return '';
}
"""

# Final pass before saying "ready": required questions that are still empty
# (given the data-jp ids of required questions), plus anything the browser's
# own form validation would refuse.
_CHECK_JS = "(ids) => {\n" + _HELPERS_JS + r"""
  const comboValue = """ + _COMBO_VALUE_JS + r""";
  const out = [], seen = new Set();
  const around = el => {
    let c = el;
    for (let i = 0; i < 3 && c.parentElement && c.parentElement.tagName !== 'FORM'; i++) c = c.parentElement;
    return (c.outerHTML || '').replace(/\s+/g, ' ').slice(0, 1500);
  };
  const add = (el, why) => {
    const label = labelOf(el);
    if (seen.has(label)) return;
    seen.add(label); out.push({label, why, html: around(el)});
  };
  for (const id of ids) {
    const el = document.querySelector(`[data-jp="${id}"]`);
    if (!el) continue;
    let empty;
    if (el.type === 'file') empty = !el.files || !el.files.length;
    else if (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-autocomplete'))
      empty = !comboValue(el);
    else empty = !txt(el.value);
    if (empty) add(el, 'still empty');
  }
  for (const el of document.querySelectorAll('input, textarea, select')) {
    if (['hidden', 'submit', 'button', 'reset', 'image'].includes(el.type)) continue;
    if (el.disabled || ignored(el) || !el.willValidate || el.checkValidity()) continue;
    if (el.type === 'checkbox' || el.type === 'radio') {
      // One question, many boxes: report the question once, and only if
      // nothing in it is ticked (a lone box is its own question)
      const g = groupOf(el);
      if (g.length >= 2) {
        if (g.some(x => x.checked)) continue;
        const label = groupLabel(g);
        if (!seen.has(label)) { seen.add(label); out.push({label, why: 'nothing ticked', html: around(el)}); }
        continue;
      }
    }
    add(el, el.validationMessage || 'the form rejects this answer');
  }
  return out;
}
"""

_CAPTCHA_JS = r"""
() => !!document.querySelector(
  '[name="g-recaptcha-response"], [name="h-captcha-response"], [name="cf-turnstile-response"], '
  + 'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="turnstile"], '
  + '.g-recaptcha, .h-captcha, .cf-turnstile')
"""

# Pages that mean the posting is gone even though they load fine
_CLOSED_TEXT = re.compile(
    r"no longer (available|accepting|open|active)|job (posting )?(was )?not found|"
    r"position has been filled|this job (has been|is) closed|couldn.t find (that|this) job|"
    r"page you.re looking for", re.I)


class FillProblem(Exception):
    """A field we tried and couldn't fill; the message says why."""

@dataclass
class FieldResult:
    label: str
    kind: str
    required: bool
    value: str = ""
    source: str = ""
    options: list[str] = field(default_factory=list)


@dataclass
class FillReport:
    job_id: str
    company: str
    title: str
    url: str
    mode: str
    started_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    filled: list[FieldResult] = field(default_factory=list)
    needs_attention: list[FieldResult] = field(default_factory=list)   # required, couldn't answer
    skipped_optional: list[FieldResult] = field(default_factory=list)
    screenshot: str = ""
    error: str = ""
    closed: bool = False         # posting is gone (404/410, or redirected away)
    captcha: bool = False        # the site checks for bots on submit — may need you then
    bot_blocked: bool = False    # the site refused the submit because the browser is automated
    submitted: bool = False      # the site confirmed the application
    submit_note: str = ""        # what happened when submitting (or why it didn't)
    ai_written: list[str] = field(default_factory=list)   # questions answered with an AI draft
    captured: dict[str, str] = field(default_factory=dict)  # handoff: what you typed for open questions
    markup: dict[str, str] = field(default_factory=dict)    # the HTML around questions the final check flagged

    @property
    def resume_attached(self) -> bool:
        return any(f.kind == "file" and f.value.lower().endswith(".pdf") for f in self.filled)

    @property
    def ready_to_submit(self) -> bool:
        return not self.error and not self.needs_attention and bool(self.filled)

    def save(self, folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "report.json"
        path.write_text(json.dumps({**asdict(self), "ready_to_submit": self.ready_to_submit,
                                    "resume_attached": self.resume_attached}, indent=2))
        return path


def application_url(job: dict[str, Any]) -> str | None:
    """The page that shows the application form, per platform."""
    platform, url = job.get("platform"), (job.get("url") or "").split("?")[0].rstrip("/")
    if platform == "greenhouse":
        # Job id from "gh-{slug}-{id}"; the hosted board page always carries the form,
        # even when the company links to its own careers site.
        m = re.match(r"gh-(.+)-(\d+)$", job.get("id", ""))
        if m:
            return f"https://job-boards.greenhouse.io/{m.group(1)}/jobs/{m.group(2)}"
        return url
    if platform == "lever":
        return url if url.endswith("/apply") else f"{url}/apply"
    if platform == "ashby":
        return url if url.endswith("/application") else f"{url}/application"
    if platform == "workable":
        # apply.workable.com/{account}/j/{shortcode}/ → the same with /apply/
        return url if url.endswith("/apply") else f"{url}/apply/"
    return None


def _dedupe(fields: list[dict]) -> list[dict]:
    """Drop twins of the same question (a dropdown widget plus its plain
    input, or one question rendered twice) — keep the most capable control."""
    rank = {"combobox": 0, "select": 1, "radio": 2, "buttons": 2, "checkboxes": 2}
    best: dict[str, dict] = {}
    order: list[str] = []
    for f in fields:
        key = f.get("label", "").strip().lower()
        if not key or f["kind"] in ("file", "checkbox"):
            order.append(id(f)); best[id(f)] = f
            continue
        if key not in best:
            order.append(key); best[key] = f
        elif rank.get(f["kind"], 9) < rank.get(best[key]["kind"], 9):
            best[key] = f
    return [best[k] for k in order]


def fill_form(page, details: dict[str, str], resume_path: Path | None,
              report: FillReport, saved: dict[str, str] | None = None,
              writer: Callable[..., Any] | None = None) -> list[dict]:
    """Fill every question on an already-open page; records results in report.
    Returns the questions found (for re-checking the form later)."""
    fields = _dedupe(page.evaluate(_ENUMERATE_JS))
    for f in fields:
        label, kind, required = f.get("label", ""), f["kind"], bool(f.get("required"))
        options = f.get("options") or []
        result = FieldResult(label=label, kind=kind, required=required,
                             options=[o["text"] if isinstance(o, dict) else o for o in options])

        if kind == "checkbox" and is_consent(label):
            result.source = "legal consent — read and tick it yourself"
            (report.needs_attention if required else report.skipped_optional).append(result)
            continue

        ans = answer_for(label, details, report.company, saved)
        done, used, entered = False, "", ""
        if ans:
            for candidate in [ans.value, *ans.alternates]:
                try:
                    entered = _apply(page, f, candidate, resume_path)
                    done = bool(entered)
                except FillProblem as e:
                    result.source = str(e)
                    _close_open_menus(page)
                except Exception as e:  # one stubborn field shouldn't stop the rest
                    result.source = f"couldn't fill: {e.__class__.__name__}"
                    _close_open_menus(page)
                if done:
                    used = candidate
                    break
            if done:
                result.value = resume_path.name if used == RESUME and resume_path else entered
                result.source = ans.source if used == ans.value else f"{ans.source} (closest option)"
                report.filled.append(result)
                continue
            if not result.source:
                result.source = f"no option matching '{ans.value}'"
        elif writer and required and kind not in ("file", "checkbox"):
            # Required question nobody answered: ask Claude — a written draft
            # for open questions, or a pick the resume settles. Else it waits for you.
            got = writer(label, kind, result.options)
            if isinstance(got, str):                     # plain draft text
                got = SimpleNamespace(value=got, source="AI draft from your resume — review it")
            if got:
                try:
                    entered = _apply(page, f, got.value, resume_path)
                except FillProblem as e:
                    entered, result.source = None, f"AI suggested '{got.value}' but {e}"
                    _close_open_menus(page)
                except Exception as e:
                    entered, result.source = None, f"couldn't fill: {e.__class__.__name__}"
                    _close_open_menus(page)
                if entered:
                    result.value, result.source = entered, got.source
                    report.filled.append(result)
                    report.ai_written.append(label)
                    continue
        if not ans and not result.source:
            result.source = "no saved answer for this question"
        (report.needs_attention if required else report.skipped_optional).append(result)

    _final_check(page, fields, report)
    return fields


def _norm_label(label: str) -> str:
    return " ".join(label.replace("*", " ").lower().split())


def _final_check(page, fields: list[dict], report: FillReport) -> None:
    """Look at the form again the way the site will: any required question
    still empty (or rejected by the browser's own validation) goes under
    "needs you", so "ready to submit" is never claimed for a form that
    would bounce. Catches choices that didn't stick and missed questions."""
    _close_open_menus(page)
    ids = [f["id"] for f in fields if f.get("required") and f.get("id")
           and f["kind"] in ("text", "textarea", "select", "combobox", "file")]
    try:
        problems = page.evaluate(_CHECK_JS, ids)
    except Exception:
        return
    flagged = {_norm_label(f.label) for f in report.needs_attention}
    for p in problems:
        key = _norm_label(p.get("label", ""))
        if key in flagged:
            continue
        flagged.add(key)
        if p.get("html"):
            report.markup[p.get("label", "") or "(unlabelled field)"] = p["html"]
        was = next((f for f in report.filled if _norm_label(f.label) == key), None)
        if was:
            report.filled.remove(was)
            was.source = f"filled '{was.value}' but the form still shows it as {p['why'].lower()} — check it"
            report.needs_attention.append(was)
        else:
            report.needs_attention.append(FieldResult(
                label=p.get("label", "") or "(unlabelled field)", kind="?", required=True,
                source=f"required — {p['why'].lower()}"))


def _apply(page, f: dict, value: str, resume_path: Path | None) -> str | None:
    """Enter one answer. Returns what the form now shows (the option text
    actually chosen, which can differ from the saved wording), or None."""
    kind = f["kind"]
    loc = lambda i: page.locator(f'[data-jp="{i}"]')  # noqa: E731
    if value == RESUME:
        if kind != "file" or not resume_path or not resume_path.exists():
            return None
        loc(f["id"]).set_input_files(str(resume_path))
        return RESUME
    if kind == "file":
        return None
    if kind in ("text", "textarea"):
        box = loc(f["id"])
        box.fill(value)
        if kind == "text" and re.search(r"location|city|where", f.get("label", ""), re.I):
            picked = _pick_suggestion(page, box, value)
            if picked:
                return picked
        return value
    if kind == "select":
        choice = pick_option(value, f["options"])
        if not choice:
            return None
        loc(f["id"]).select_option(label=choice)
        return choice
    if kind in ("radio", "buttons"):
        choice = pick_option(value, [o["text"] for o in f["options"]])
        if not choice:
            return None
        opt = next(o for o in f["options"] if o["text"] == choice)
        if kind == "radio":
            el = loc(opt["id"])
            try:
                el.check(timeout=3000)
            except Exception:
                # the input is hidden behind a styled wrapper: click what the person clicks
                wrapper = el.locator("xpath=ancestor::*[@role='radio'][1] | ancestor::label[1]").first
                if wrapper.count():
                    wrapper.click(timeout=3000)
                else:
                    el.evaluate("el => el.click()")
                page.wait_for_timeout(250)
                ok = el.is_checked() or (wrapper.count() and wrapper.get_attribute("aria-checked") == "true")
                if not ok:
                    raise FillProblem(f"couldn't select '{choice}'")
        else:
            loc(opt["id"]).click()
        return choice
    if kind == "combobox":
        return _fill_combobox(page, loc(f["id"]), value, f.get("label", ""))
    if kind == "checkboxes":
        # Saved answer like "YouTube, Other" — tick each matching option
        wanted = [w.strip() for w in value.split(",") if w.strip()]
        texts = [o["text"] for o in f["options"]]
        picks = [pick_option(w, texts) for w in wanted]
        if not wanted or None in picks:
            return None
        for p in picks:
            loc(f["options"][texts.index(p)]["id"]).check()
        return ", ".join(picks)
    if kind == "checkbox":
        if value.lower() in ("yes", "true"):
            loc(f["id"]).check()
            return "Yes"
        return None
    return None


def _menu_options(page, box, wait_ms: int) -> tuple[Any, list[str], bool]:
    """Options of THIS dropdown's own list, waiting up to wait_ms for them.
    Returns (locator, texts, scoped). scoped=False means the box doesn't say
    which list is its own, so every visible option on the page is used."""
    deadline = wait_ms
    while True:
        texts = box.evaluate(_MENU_OPTIONS_JS)
        if texts:
            return page.locator("[data-jp-opt]"), texts, True
        if texts is None:                 # no list linked to this box — page-wide fallback
            opts = page.locator('[role="option"]:visible')
            loose = [t.strip() for t in opts.all_inner_texts()]
            if loose:
                return opts, loose, False
        if deadline <= 0:
            return None, [], texts is not None
        page.wait_for_timeout(200)
        deadline -= 200


_SUGGESTIONS = (".pac-container .pac-item, [role=listbox] [role=option], [role=option], "
                "ul[class*=suggest] li, div[class*=suggest] li, [class*=autocomplete] li, "
                "[class*=dropdown-results] > *, [class*=typeahead] li")


def _pick_suggestion(page, box, value: str) -> str | None:
    """A plain text box that turns out to be a place search (Lever's
    "Current location" uses Google Places): typing alone leaves it empty
    until a suggestion is chosen. Type the city, take the first suggestion
    that starts with it (waiting up to 3 s for the list, which comes from a
    remote service), then move on and confirm the box kept a value."""
    city = value.split(",")[0].strip()
    try:
        box.fill("")
        box.press_sequentially(city, delay=40)   # real keystrokes: some pickers listen for keyup, not input
        items = page.locator(_SUGGESTIONS)
        for _ in range(10):                     # up to ~3 s for suggestions to arrive
            page.wait_for_timeout(300)
            if any(items.nth(i).is_visible() for i in range(min(items.count(), 8))):
                break
        n = min(items.count(), 8)
        clicked = False
        for i in range(n):
            it = items.nth(i)
            if not it.is_visible():
                continue
            text = " ".join((it.inner_text() or "").split())
            if text.lower().startswith(city.lower()):
                it.click()
                clicked = True
                break
        if not clicked:
            box.fill(value)                     # no usable suggestion: a plain field, or one to check
            return None                         # (never Enter here: that submits the form)
        page.wait_for_timeout(300)
        box.press("Tab")                        # leave the field, as a person would
        page.wait_for_timeout(300)
        shown = box.input_value() if box.count() else ""
        if shown:
            return shown
        box.fill(value)
    except Exception:
        try:
            box.fill(value)
        except Exception:
            pass
    return None


def _fill_combobox(page, box, value: str, label: str) -> str:
    """Searchable or click-only dropdown (react-select and friends).

    1. Click it open and look for the option in its own list — click-only
       Yes/No dropdowns don't accept typing at all.
    2. If not there and the box accepts typing, type a short query (just the
       city for location searches) and wait for suggestions.
    3. Click the option, then check the dropdown really shows it.
    Raises FillProblem with what it saw when it can't.
    """
    is_place = bool(re.search(r"location|city|where", label, re.I))
    _close_open_menus(page)
    box.click()
    opts, texts, _ = _menu_options(page, box, 4000)
    choice = pick_option(value, texts)
    seen = texts

    typed = False
    if not choice and box.is_editable():
        typed = True
        query = value
        if is_place:
            query = value.split(",")[0]                  # "New York, NY" → "New York"
        elif value == "Decline to self-identify":
            query = "decline"
        box.fill(query)
        opts, texts, _ = _menu_options(page, box, 6000)
        seen = texts or seen
        choice = pick_option(value, texts) or (
            # location suggestions read "New York, NY, USA" — accept the first that starts with the city
            next((t for t in texts if t.lower().startswith(query.lower())), None) if is_place else None)

    if not choice:
        # Leave the question blank and the menu closed. Deleting the typed
        # search reopens react-select's menu (any input change does), so
        # always finish by closing it — a menu left open covers the
        # questions below it.
        if typed:
            box.press("ControlOrMeta+a")
            box.press("Delete")
        _close_open_menus(page)
        if not seen:
            raise FillProblem(f"the dropdown didn't show any options for '{value}'")
        shown = ", ".join(f"'{t}'" for t in seen[:6]) + (f" (+{len(seen) - 6} more)" if len(seen) > 6 else "")
        raise FillProblem(f"no option matching '{value}' — it offered {shown}")

    opts.nth(texts.index(choice)).click()
    page.wait_for_timeout(150)
    shown = box.evaluate(_COMBO_VALUE_JS)
    if not shown:
        _close_open_menus(page)
        raise FillProblem(f"picked '{choice}' but the dropdown didn't keep it")
    _close_open_menus(page)
    return choice


def _close_open_menus(page) -> None:
    """Close any dropdown left open so it can't cover the next question.
    Escape goes to the open box itself — pressed elsewhere it may be ignored."""
    for _ in range(3):
        expanded = page.locator('[aria-expanded="true"]')
        if not expanded.count():
            return
        try:
            expanded.first.press("Escape", timeout=1000)
        except Exception:
            page.keyboard.press("Escape")
        page.wait_for_timeout(150)


# ── Submitting ─────────────────────────────────────────────────────────

# What a site shows after it accepted an application. Only text that wasn't
# on the page before clicking counts (job pages often say "thank you for
# your interest" up front).
_CONFIRM_TEXT = re.compile(
    r"thank(s| you) for (applying|your application|submitting|applying to)|"
    r"application (was |has been )?(successfully )?(submitted|received|sent)|"
    r"we.ve received your application|successfully (applied|submitted)", re.I)
_CONFIRM_URL = re.compile(r"confirmation|thank|submitted|success", re.I)
_CODE_TEXT = re.compile(
    r"(security|verification) code|code (has been |was )?sent|enter the (\d+.character )?code|"
    r"check your (e-?mail|inbox) for (a|the) code", re.I)
_ERROR_TEXT = re.compile(
    r"there (was|were) (an? )?(error|problem)s?|please (fix|correct|complete)|"
    r"(is|are) required|can.t be blank|something went wrong|could not (be )?submit|"
    r"unable to submit|try again", re.I)
# The site refused the submit because the browser looks automated (Ashby:
# "flagged as possible spam"). Not something to get around: the answer is
# to submit from your own browser.
_BOT_BLOCK = re.compile(r"flagged as (possible )?spam|suspicious (activity|traffic)|automated (traffic|requests?|browser)|"
                        r"unusual (activity|traffic)|we couldn.t submit your application", re.I)
# Sites that refuse a submit from an automated browser (Ashby flags it as spam,
# or puts up a CAPTCHA). The bot prepares everything; you press Submit in your own browser.
NO_BOT_SUBMIT = {"ashby"}


def bot_may_submit(job: dict[str, Any]) -> bool:
    return (job.get("platform") or "") not in NO_BOT_SUBMIT


BOT_BLOCK_NOTE = ("the site refused the submit as possible spam — it blocks automated browsers. Open the "
                  "posting in your own browser and use Finish it yourself (every answer has a Copy button, "
                  "the tailored resume is in the application folder)")
_SUBMIT_NAME = re.compile(r"^\s*(submit( your)?( application)?|send application|apply( now)?)\s*$", re.I)

_CHALLENGE_JS = r"""
() => [...document.querySelectorAll('iframe[src*="recaptcha"][src*="bframe"], iframe[src*="hcaptcha"], '
                                    + 'iframe[src*="challenges.cloudflare"]')]
  .some(f => {
    const r = f.getBoundingClientRect();
    const shown = f.checkVisibility ? f.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}) : true;
    return shown && r.width > 50 && r.height > 50;
  })
"""


def _new_match(rx: re.Pattern, text: str, before: str) -> str:
    """First match of rx in text that wasn't already on the page before."""
    for m in rx.finditer(text):
        if m.group(0).lower() not in before.lower():
            start = max(0, m.start() - 60)
            return " ".join(text[start:m.end() + 80].split())
    return ""


def _body_text(page) -> str:
    try:
        return page.inner_text("body", timeout=3000)
    except Exception:
        return ""                          # mid-navigation


def _submit_button(page):
    btn = page.get_by_role("button", name=_SUBMIT_NAME)
    for i in range(btn.count()):
        if btn.nth(i).is_visible():
            return btn.nth(i)
    loose = page.locator("form button[type=submit], form input[type=submit]")
    for i in range(loose.count()):
        if loose.nth(i).is_visible():
            return loose.nth(i)
    return None


_ENTER_CODE_JS = r"""
(code) => {
  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 &&
                      getComputedStyle(el).visibility !== 'hidden'; };
  const boxes = [...document.querySelectorAll('input')].filter(el =>
    vis(el) && ['text', 'tel', 'number', ''].includes((el.type || '').toLowerCase()) && !el.value && !el.disabled);
  const set = (el, v) => {
    const proto = Object.getPrototypeOf(el);
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, v);
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  };
  if (boxes.length >= code.length && boxes.slice(0, code.length).every(b => (b.maxLength || 99) <= 2)) {
    [...code].forEach((ch, i) => set(boxes[i], ch));
  } else if (boxes.length) {
    set(boxes[0], code);
  } else return false;
  const btn = [...document.querySelectorAll('button, input[type=submit]')].find(b => vis(b) &&
    /submit|verify|confirm|continue/i.test(b.innerText || b.value || ''));
  if (btn) btn.click();
  return true;
}
"""


def submit_application(page, report: FillReport, out_dir: Path,
                       ask_human: Callable[[str], bool] | None = None,
                       wait_seconds: int = 60,
                       get_code: Callable[[str], str | None] | None = None) -> None:
    """Click Submit and wait for the site to confirm. A CAPTCHA challenge or
    an emailed verification code is handed to the person (ask_human shows
    the message and returns once they're done) — never worked around."""
    report.mode = "submit"
    btn = _submit_button(page)
    if btn is None:
        report.submit_note = "couldn't find the Submit button — nothing was sent"
        return
    before_url, before = page.url, _body_text(page)
    btn.scroll_into_view_if_needed()
    btn.click()

    asked: set[str] = set()
    waited, limit = 0, wait_seconds
    while waited < limit:
        page.wait_for_timeout(1000)
        waited += 1
        text, url = _body_text(page), page.url
        if (url != before_url and _CONFIRM_URL.search(url)) or _new_match(_CONFIRM_TEXT, text, before):
            report.submitted = True
            report.submit_note = "the site confirmed your application"
            break
        handoff = None
        if "code" not in asked and _new_match(_CODE_TEXT, text, before):
            handoff = ("code", "The site emailed you a verification code. Type it into the "
                               "browser and finish submitting there.")
        elif "captcha" not in asked and page.evaluate(_CHALLENGE_JS):
            handoff = ("captcha", "The site is showing a CAPTCHA. Solve it in the browser "
                                  "(and press Submit again if it asks).")
        if handoff:
            asked.add(handoff[0])
            if handoff[0] == "code" and get_code:
                # Unattended: the code reaches you by phone, you reply, it's typed in here
                code = (get_code(f"{report.company}: the site emailed you a security code to finish "
                                 f"submitting {report.title}.") or "").strip()
                if code and page.evaluate(_ENTER_CODE_JS, code):
                    limit = waited + 45
                    continue
                report.submit_note = "stopped: the site wants the emailed security code and none arrived in time"
                break
            if ask_human and ask_human(handoff[1]):
                limit = waited + 30            # give the site time to confirm after you
                continue
            report.submit_note = (f"stopped: the site wants a {handoff[0]} — "
                                  "run with --headed to handle it yourself")
            break
        if _new_match(_BOT_BLOCK, text, before):
            report.bot_blocked = True
            report.submit_note = BOT_BLOCK_NOTE
            break
        if waited >= 8:
            problem = _new_match(_ERROR_TEXT, text, before)
            if problem:
                report.submit_note = f"the site reported a problem: “{problem[:160]}”"
                break
    else:
        report.submit_note = ("clicked Submit but saw no confirmation — check your email "
                              "and the screenshot before trying again")
    shot = out_dir / "submitted.png"
    try:
        page.screenshot(path=str(shot), full_page=True)
        report.screenshot = str(shot)
    except Exception:
        pass


# What you entered for the questions the bot couldn't answer (handoff mode)
_READ_VALUES_JS = "(items) => {\n" + _HELPERS_JS + r"""
  const comboValue = """ + _COMBO_VALUE_JS + r""";
  const q = id => document.querySelector(`[data-jp="${id}"]`);
  const out = {};
  for (const it of items) {
    let v = '';
    if (it.kind === 'radio' || it.kind === 'checkboxes') {
      v = it.opts.filter(o => q(o.id)?.checked).map(o => o.text).join(', ');
    } else if (it.kind === 'buttons') {
      v = it.opts.filter(o => { const b = q(o.id);
        return b && (b.getAttribute('aria-pressed') === 'true' || /selected|active|checked/i.test(b.className)); })
        .map(o => o.text).join(', ');
    } else {
      const el = q(it.id);
      if (!el || el.type === 'file') continue;
      if (el.tagName === 'SELECT') v = el.selectedIndex >= 0 ? el.options[el.selectedIndex].text : '';
      else if (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-autocomplete')) v = comboValue(el);
      else if (el.type === 'checkbox') v = el.checked ? 'Yes' : '';
      else v = el.value;
    }
    v = (v || '').trim();
    if (v && !/^(select|choose)\b/i.test(v)) out[it.key] = v;
  }
  return out;
}
"""


_RESUME_WORDS = re.compile(r"resume|\bcv\b|curriculum", re.I)


def swap_resume(page, report: FillReport, fields: list[dict], pdf: Path, original: Path | None = None) -> bool:
    """Put a resume that finished late into the form's resume field, and
    confirm the page shows its name. Upload widgets that already hold a file
    (Ashby, Workable) ignore a file set straight on their input and only
    take one from their Replace button's chooser, so that goes first; then
    the input the bot tagged; then any resume file input outside the
    autofill box."""
    old_name = next((x.value for x in report.filled if x.kind == "file" and x.value), "")

    def shown(name: str = pdf.name) -> bool:
        # The new name must appear wherever the old one was shown; a bare
        # <input type=file> shows nothing, so there the input's file counts
        try:
            return bool(page.wait_for_function(
                """([name, old]) => {
                    const body = document.body.innerText;
                    if (body.includes(name)) return true;
                    if (old && body.includes(old)) return false;
                    return [...document.querySelectorAll('input[type=file]')]
                        .some(i => i.files && i.files[0] && i.files[0].name === name); }""",
                arg=[name, old_name if name == pdf.name else ""], timeout=2500))
        except Exception:
            return False

    def near_resume(el) -> bool:
        try:
            around = el.evaluate("""el => { if (el.closest('[class*="autofill" i]')) return '';
                let p = el; for (let k = 0; k < 6 && p && p.parentElement; k++) p = p.parentElement;
                return (p && p.innerText || '').slice(0, 600); }""")
        except Exception:
            return False
        return bool(_RESUME_WORDS.search(around or ""))

    def attach(path: Path) -> tuple[bool, bool]:
        """(attached, tried) through the three routes."""
        return _attach_routes(page, fields, path, near_resume, shown, pdf)

    ok, tried = attach(pdf)
    if ok:
        return _note_swap(report, pdf)
    # 4. New Greenhouse hides the upload control once a file is on: remove the
    # old file, then attach; if that fails, put the old one back
    if not tried and _remove_attached(page, near_resume, old_name):
        ok, tried = attach(pdf)
        if ok:
            return _note_swap(report, pdf)
        if original and Path(original).exists():
            attach(Path(original))                          # don't leave the form without a resume
    report.submit_note = ("couldn't attach the tailored resume" +
                          (" (the site didn't take the file)" if tried else " (no resume upload found)"))
    return False


def _attach_routes(page, fields, path: Path, near_resume, shown, pdf: Path) -> tuple[bool, bool]:
    tried = False
    # 1. the widget's own Replace / Upload button opens a file chooser
    try:
        btn = page.get_by_role("button", name=re.compile(r"replace|upload|choose|attach|browse", re.I))
        for i in range(min(btn.count(), 6)):
            b = btn.nth(i)
            if not b.is_visible() or not near_resume(b):
                continue
            with page.expect_file_chooser(timeout=3000) as fc:
                b.click(timeout=3000)
            fc.value.set_files(str(path))
            tried = True
            if shown(path.name):
                return True, tried
    except Exception:
        pass
    # 2. the input the bot filled the first time
    for f in fields:
        if f.get("kind") != "file" or not _RESUME_WORDS.search(f.get("label", "")):
            continue
        try:
            page.locator(f'[data-jp="{f["id"]}"]').set_input_files(str(path), timeout=3000)
            tried = True
        except Exception:
            continue
        if shown(path.name):
            return True, tried
    # 3. any file input in a resume block, outside the autofill box
    try:
        n = page.locator("input[type=file]").count()
    except Exception:
        n = 0
    for i in range(n):
        inp = page.locator("input[type=file]").nth(i)
        if not near_resume(inp):
            continue
        try:
            inp.set_input_files(str(path), timeout=3000)
            tried = True
        except Exception:
            continue
        if shown(path.name):
            return True, tried
    return False, tried


def _remove_attached(page, near_resume, old_name: str) -> bool:
    """Click the remove control next to the attached resume (new Greenhouse
    shows only the file name and an × once a file is on)."""
    try:
        ctl = page.locator("button, [role=button], a").filter(
            has_text=re.compile(r"^\s*(remove|delete|×|x|clear)\s*$", re.I))
        labelled = page.locator("[aria-label*='remove' i], [aria-label*='delete' i], [title*='remove' i]")
        for cand in (labelled, ctl):
            for i in range(min(cand.count(), 6)):
                b = cand.nth(i)
                if not b.is_visible() or not near_resume(b):
                    continue
                if old_name and not b.evaluate("(el, name) => { let p = el; for (let k = 0; k < 4 && p && p.parentElement; k++) p = p.parentElement; return (p && p.innerText || '').includes(name); }", old_name):
                    continue
                b.click(timeout=3000)
                page.wait_for_timeout(600)
                return True
    except Exception:
        pass
    return False


def _note_swap(report: FillReport, pdf: Path) -> bool:
    for x in report.filled:
        if x.kind == "file":
            x.value = pdf.name
    report.submit_note = f"tailored resume {pdf.name} attached while you were filling"
    return True


def wait_for_you(page, report: FillReport, fields: list[dict], out_dir: Path,
                 timeout_s: int = 1800, late_resume: Callable[[], Path | None] | None = None,
                 say: Callable[[str], None] | None = None, original: Path | None = None) -> None:
    """Handoff: the form is filled as far as the bot can go. You finish it in
    the open browser and press Submit yourself. Meanwhile this watches the
    questions you're answering (so they can be saved for next time) and the
    page, until the site confirms the application, the browser is closed,
    or the time runs out."""
    report.mode = "handoff"
    open_labels = {_norm_label(f.label) for f in report.needs_attention}
    items = []
    for f in fields:
        if _norm_label(f.get("label", "")) not in open_labels or f["kind"] == "file":
            continue
        opts = [o for o in f.get("options") or [] if isinstance(o, dict)]
        items.append({"key": f["label"], "kind": f["kind"], "id": f.get("id"), "opts": opts})
    try:
        before_url, before = page.url, _body_text(page)
    except Exception:
        report.submit_note = "the browser closed before you submitted"
        return
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            page.wait_for_timeout(1000)
            if late_resume:
                pdf = late_resume()
                if pdf:
                    late_resume = None
                    ok = swap_resume(page, report, fields, pdf, original)
                    if say:
                        say(f"✓ attached the tailored resume {pdf.name} to the open form — you can submit"
                            if ok else f"! {report.submit_note} — attach {pdf} yourself (Replace button)")
            if items:
                try:
                    report.captured.update(page.evaluate(_READ_VALUES_JS, items) or {})
                except Exception:
                    pass                          # mid-navigation
            text, url = _body_text(page), page.url
        except Exception:
            report.submit_note = "the browser closed before the site confirmed — not marked applied"
            return
        if (url != before_url and _CONFIRM_URL.search(url)) or _new_match(_CONFIRM_TEXT, text, before):
            report.submitted = True
            report.submit_note = "you submitted it and the site confirmed"
            break
        if _new_match(_BOT_BLOCK, text, before):
            report.bot_blocked = True
            report.submit_note = BOT_BLOCK_NOTE
            if say:
                say("✗ " + BOT_BLOCK_NOTE)
            break
    else:
        report.submit_note = f"no confirmation within {timeout_s // 60} minutes — not marked applied"
    try:
        shot = out_dir / "submitted.png"
        page.screenshot(path=str(shot), full_page=True)
        report.screenshot = str(shot)
    except Exception:
        pass


def recheck(page, fields: list[dict]) -> list[str]:
    """Labels of required questions still empty right now (after you've
    had a chance to fill them in the browser)."""
    ids = [f["id"] for f in fields if f.get("required") and f.get("id")
           and f["kind"] in ("text", "textarea", "select", "combobox", "file")]
    try:
        return [p.get("label") or "(unlabelled field)" for p in page.evaluate(_CHECK_JS, ids)]
    except Exception:
        return ["(couldn't read the form)"]


def practice_apply(job: dict[str, Any], details: dict[str, str], resume_path: Path | None,
                   out_dir: Path, url: str | None = None, headless: bool = True,
                   saved: dict[str, str] | None = None,
                   on_filled: Callable[[FillReport], bool] | None = None,
                   ask_human: Callable[[str], bool] | None = None,
                   writer: Callable[..., Any] | None = None,
                   handoff_s: int | None = None,
                   get_code: Callable[[str], str | None] | None = None,
                   late_resume: Callable[[], Path | None] | None = None,
                   say: Callable[[str], None] | None = None) -> FillReport:
    """Open the application, fill it, screenshot it.

    Submits only if on_filled(report) — called while the filled form is
    still open — returns True, and then only once every required question
    is answered."""
    from playwright.sync_api import sync_playwright, Error as PWError

    report = FillReport(job_id=job["id"], company=job.get("company", ""),
                        title=job.get("title", ""), url="", mode="practice")
    target = url or application_url(job)
    if not target:
        report.error = f"auto-apply doesn't support {job.get('platform')} yet"
        report.save(out_dir)
        return report
    report.url = target

    with sync_playwright() as pw:
        browser = _launch(pw, headless)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_default_timeout(8000)      # no 30-second hangs on one stubborn field
            response = page.goto(target, wait_until="domcontentloaded", timeout=45000)
            out_dir.mkdir(parents=True, exist_ok=True)
            shot = out_dir / "filled.png"
            if response is not None and response.status in (404, 410):
                report.closed = True
                report.error = f"job closed — the posting returns {response.status} (feeds can lag)"
                report.save(out_dir)
                return report
            if _redirected_away(target, page.url):
                # The company may host its own careers site and send the board
                # page there (Stripe): the embed form still works if the job is open
                embed = embed_url(job)
                if embed and board_says_open(job):           # the board API confirms it's open
                    try:
                        response = page.goto(embed, wait_until="domcontentloaded", timeout=45000)
                        if response is not None and response.status < 400 and not _redirected_away(embed, page.url):
                            report.url = target = embed
                    except PWError:
                        pass
                if target != embed:
                    report.closed = True
                    report.error = "job closed — the site sends you back to its job list (feeds can lag)"
                    report.save(out_dir)
                    return report
            # Forms on Ashby/new Greenhouse are drawn by JavaScript after load
            try:
                page.wait_for_selector(
                    "form input:not([type=hidden]), form textarea, input[type=email], input[type=file]",
                    timeout=20000)
            except PWError:
                page.screenshot(path=str(shot), full_page=True)
                report.screenshot = str(shot)
                body = page.inner_text("body") if page.locator("body").count() else ""
                if _redirected_away(target, page.url) or _CLOSED_TEXT.search(body or ""):
                    report.closed = True
                    report.error = "job closed — the page says the posting is gone (feeds can lag)"
                else:
                    report.error = ("no application form on the page (it may need a click, a login, "
                                    "or the job closed) — see the screenshot")
                report.save(out_dir)
                return report
            page.wait_for_timeout(1500)          # let late widgets finish rendering
            report.captcha = bool(page.evaluate(_CAPTCHA_JS))
            fields = fill_form(page, details, resume_path, report, saved, writer)
            if not report.filled and not report.needs_attention:
                report.error = "found the page but no questions it could read — see the screenshot"
            page.screenshot(path=str(shot), full_page=True)
            report.screenshot = str(shot)
            if handoff_s and not report.error:
                if on_filled:
                    on_filled(report)            # prints what's filled / what needs you
                wait_for_you(page, report, fields, out_dir, handoff_s, late_resume=late_resume, say=say,
                             original=resume_path)
            elif on_filled and not report.error and on_filled(report):
                missing = recheck(page, fields)
                if missing:
                    report.submit_note = ("not sent — still empty: " + "; ".join(m[:60] for m in missing[:5]))
                else:
                    submit_application(page, report, out_dir, ask_human, get_code=get_code)
        except PWError as e:
            report.error = str(e).splitlines()[0][:300]
        finally:
            browser.close()
    report.save(out_dir)
    return report


def embed_url(job: dict[str, Any]) -> str:
    """Greenhouse's embeddable application form, which carries the form even
    when the company sends the board page to its own careers site (Stripe,
    Airbnb). Empty for other platforms."""
    m = re.match(r"gh-(.+)-(\d+)$", job.get("id", "") or "")
    if job.get("platform") != "greenhouse" or not m:
        return ""
    return f"https://job-boards.greenhouse.io/embed/job_app?for={m.group(1)}&token={m.group(2)}"


def board_says_open(job: dict[str, Any]) -> bool | None:
    """Ask the board's API whether the posting still exists: True / False,
    None when it can't be asked (other platforms, network)."""
    m = re.match(r"gh-(.+)-(\d+)$", job.get("id", "") or "")
    if job.get("platform") != "greenhouse" or not m:
        return None
    try:
        import httpx
        r = httpx.get(f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs/{m.group(2)}", timeout=10)
    except Exception:
        return None
    if r.status_code == 200:
        return True
    if r.status_code == 404:
        return False
    return None


def _redirected_away(target: str, final: str) -> bool:
    """Greenhouse answers a closed job by redirecting to the board with
    ?error=true; other boards drop you back on the job list."""
    if not final or final == target:
        return False
    if "error=true" in final:
        return True
    if "/jobs/" in target and "/jobs/" not in final:
        return True
    if "/embed/job_app" in target and "job_app" not in final:       # the embed form went elsewhere
        return True
    return False


def _launch(pw, headless: bool):
    """Playwright's own Chromium if installed, else the system Chrome."""
    try:
        return pw.chromium.launch(headless=headless)
    except Exception:
        return pw.chromium.launch(headless=headless, channel="chrome")
