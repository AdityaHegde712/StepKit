"""The player page, built as a string. No template engine, no build step, one file.

**Why there is no `jinja2` here.** Adding a dependency is a hard stop in this project, and
this page is not a templating problem: it is a dozen small functions returning strings,
each one taking typed values out of a frozen `GuideDocument`. The cost of the choice is
that escaping is the author's job rather than the engine's, which is why there is exactly
one way a value reaches the output -- `_text` -- and a probe that plants a `<script>` in
`source_filename` and reads the rendered bytes.

**Everything interpolated is escaped, including the values that look safe today.**
`source_filename` comes off an anonymous upload. `instruction` is `None` in Phase 0 and
becomes VLM output in Phase 2, which is a model's rendering of bytes out of a stranger's
PDF. `image_urls` are built by `BlobStore.url` from a digest, which is the one value here
that cannot carry a quote -- and it is escaped anyway, because "this one is safe" is the
sentence that precedes every stored-XSS finding in this repository's history.

**No string this module emits reaches JavaScript.** The script reads the step count out of
a `data-` attribute and the step bodies out of the DOM; it is handed no interpolated text
at all. That is deliberate: HTML escaping is not JavaScript escaping, and a module that
did both would need two correct answers instead of one.

**One step per screen, and the server picks which one.** The whole document is in the
document -- every step's markup and every `<img>` -- with one section visible. First paint
is the requested step with its image already in the markup, so there is no spinner and no
client fetch for content, which is AC1. Navigation is then a class change, which is why
it is instant on a phone over a hotspot.
"""

from __future__ import annotations

import base64
import hashlib
from html import escape
from typing import Final

from stepkit_core.domain import GuideDocument

__all__ = [
    "CONTENT_SECURITY_POLICY",
    "NOT_FOUND_BODY",
    "NO_INSTRUCTION_PLACEHOLDER",
    "NO_STEPS_BODY",
    "clamp_step",
    "parse_step",
    "render_guide_page",
    "render_not_found_page",
]

#: What `DocumentStep.instruction is None` renders as. The substitution happens here and
#: not in the payload, exactly as `DocumentStep`'s docstring requires (D-014.4): a Phase 0
#: guide and a Phase 2 guide whose model emitted this sentence must stay distinguishable
#: in the stored document, so the placeholder may only exist at render time.
NO_INSTRUCTION_PLACEHOLDER: Final = "No instruction text yet."

NO_STEPS_BODY: Final = (
    "This guide has no steps to show yet. The pipeline may still be working on it."
)

#: The same sentence `/player/{slug}` publishes, in a page instead of a JSON body. One
#: wording for a missing guide, an unready guide and a guide whose rows no longer
#: assemble -- a page that said which would be the enumeration oracle the JSON route
#: deliberately is not.
NOT_FOUND_BODY: Final = "No guide is published at this address."

#: Dark minimal flat, the project's house style. Stated as tokens on `:root` so the dark
#: block below redefines values and not rules.
_CSS: Final = """
:root{
  --bg:#f6f6f7; --surface:#ffffff; --fg:#17181a; --muted:#5d6066;
  --line:#d9dadd; --accent:#3d7bfd; --shadow:rgba(0,0,0,.10);
}
@media (prefers-color-scheme: dark){
  :root{
    --bg:#121212; --surface:#1b1c1f; --fg:#ececee; --muted:#9a9ca3;
    --line:#2b2d31; --accent:#6f9bff; --shadow:rgba(0,0,0,.55);
  }
}
*,*::before,*::after{box-sizing:border-box}
html,body{margin:0;padding:0;max-width:100%}
body{
  background:var(--bg); color:var(--fg); min-height:100svh;
  font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  -webkit-text-size-adjust:100%;
  display:flex; flex-direction:column;
}
.masthead{
  padding:12px 16px calc(12px + env(safe-area-inset-top)) 16px;
  border-bottom:1px solid var(--line); background:var(--surface);
}
.masthead h1{
  margin:0; font-size:15px; font-weight:600; letter-spacing:.01em;
  overflow-wrap:anywhere;
}
.masthead p{margin:2px 0 0;font-size:12px;color:var(--muted)}
main{flex:1 1 auto; display:flex; flex-direction:column; min-height:0; padding:0 16px}
.step{flex:1 1 auto; display:flex; flex-direction:column; min-height:0; padding:12px 0}
.step[hidden]{display:none}
.frame{
  flex:1 1 auto; min-height:0; display:flex; align-items:center; justify-content:center;
  background:var(--surface); border:1px solid var(--line); border-radius:14px;
  overflow:hidden; box-shadow:0 1px 3px var(--shadow);
  /* Let the browser do pinch and double-tap zoom. No custom zoom engine. */
  touch-action:pinch-zoom;
}
.frame img{
  max-width:100%; max-height:100%; width:auto; height:auto;
  display:block; object-fit:contain;
}
.frame .missing{padding:24px;color:var(--muted);font-size:14px;text-align:center}
.instruction{
  margin:14px 2px 0; font-size:17px; line-height:1.45; overflow-wrap:anywhere;
}
.instruction.empty{color:var(--muted); font-style:italic; font-size:15px}
.empty-guide{
  flex:1 1 auto; display:flex; align-items:center; justify-content:center;
  padding:32px 8px; color:var(--muted); text-align:center;
}
nav{
  display:flex; align-items:center; gap:12px; background:var(--surface);
  border-top:1px solid var(--line);
  padding:10px 16px calc(10px + env(safe-area-inset-bottom)) 16px;
}
nav button{
  flex:1 1 0; min-width:0; min-height:48px; font-size:16px; font-weight:600;
  color:var(--fg); background:var(--bg); border:1px solid var(--line);
  border-radius:12px; cursor:pointer; -webkit-tap-highlight-color:transparent;
}
nav button:active{background:var(--accent); border-color:var(--accent); color:#fff}
nav button[disabled]{opacity:.38; cursor:default}
#progress{
  flex:0 0 auto; font-variant-numeric:tabular-nums; font-size:14px; color:var(--muted);
  min-width:64px; text-align:center;
}
"""

#: Reads the step count off `data-total`, nothing else. See the module docstring for why
#: it is handed no interpolated string.
_JS: Final = """
(function(){
  var root=document.getElementById('player');
  if(!root)return;
  var total=parseInt(root.getAttribute('data-total'),10)||0;
  if(total<1)return;
  var steps=root.querySelectorAll('.step');
  var prev=document.getElementById('prev');
  var next=document.getElementById('next');
  var progress=document.getElementById('progress');
  var current=parseInt(root.getAttribute('data-step'),10)||1;

  function clamp(n){return n<1?1:(n>total?total:n);}

  function show(n,push){
    n=clamp(n);
    for(var i=0;i<steps.length;i++){
      var on=(i+1)===n;
      steps[i].hidden=!on;
      var img=steps[i].querySelector('img');
      if(on&&img&&img.getAttribute('loading')==='lazy'){img.setAttribute('loading','eager');}
    }
    current=n;
    root.setAttribute('data-step',String(n));
    progress.textContent=n+' / '+total;
    prev.disabled=(n===1);
    next.disabled=(n===total);
    if(push){
      var url=window.location.pathname+(n===1?'':'?step='+n);
      window.history.pushState({step:n},'',url);
    }
  }

  function fromLocation(){
    var m=/[?&]step=(\\d+)/.exec(window.location.search);
    return m?clamp(parseInt(m[1],10)):1;
  }

  prev.addEventListener('click',function(){show(current-1,true);});
  next.addEventListener('click',function(){show(current+1,true);});
  window.addEventListener('popstate',function(){show(fromLocation(),false);});
  document.addEventListener('keydown',function(e){
    if(e.key==='ArrowRight'){show(current+1,true);}
    else if(e.key==='ArrowLeft'){show(current-1,true);}
  });

  var x0=null,y0=null;
  root.addEventListener('touchstart',function(e){
    if(e.touches.length!==1){x0=null;return;}
    x0=e.touches[0].clientX;y0=e.touches[0].clientY;
  },{passive:true});
  root.addEventListener('touchend',function(e){
    if(x0===null||e.changedTouches.length!==1)return;
    var dx=e.changedTouches[0].clientX-x0;
    var dy=e.changedTouches[0].clientY-y0;
    x0=null;
    if(Math.abs(dx)<48||Math.abs(dx)<Math.abs(dy))return;
    show(dx<0?current+1:current-1,true);
  },{passive:true});

  show(current,false);
})();
"""


def _text(value: object) -> str:
    """The one way a value becomes output. Quotes included, for attribute contexts."""
    return escape(str(value), quote=True)


def parse_step(raw: str | None) -> int:
    """`?step=` as an integer, forgivingly. Anything unreadable is step 1.

    Lenient on purpose: this address is printed on furniture and typed by hand, and a
    422 with a pydantic error list is not a thing to show somebody holding a screwdriver.
    The value is clamped against the real step count by `clamp_step`, so a hostile value
    is a presentation question and never an index.
    """
    if raw is None:
        return 1
    try:
        return int(raw.strip())
    except (TypeError, ValueError):
        return 1


def clamp_step(step: int, total: int) -> int:
    """Into `1..total`, or 1 for a guide with no steps."""
    if total < 1:
        return 1
    return max(1, min(step, total))


def _document_shell(title: str, body: str, *, extra_head: str = "") -> str:
    """One `<html>` for every page this module makes, 404 included."""
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1, '
        'viewport-fit=cover">\n'
        '<meta name="color-scheme" content="light dark">\n'
        '<meta name="referrer" content="no-referrer">\n'
        f"<title>{_text(title)}</title>\n"
        f"<style>{_CSS}</style>\n"
        f"{extra_head}"
        "</head>\n"
        "<body>\n"
        f"{body}\n"
        "</body>\n"
        "</html>\n"
    )


def _image(url: str, ordinal: int, *, active: bool) -> str:
    """One step's picture. `alt` names the step, because the picture *is* the step."""
    loading = "eager" if active else "lazy"
    return f'<img src="{_text(url)}" alt="Step {ordinal}" loading="{loading}" decoding="async">'


def _step_section(
    ordinal: int, instruction: str | None, image_urls: tuple[str, ...], *, active: bool
) -> str:
    """One screen: the picture, then the sentence."""
    hidden = "" if active else " hidden"
    if image_urls:
        frame = _image(image_urls[0], ordinal, active=active)
    else:
        frame = '<p class="missing">No picture for this step.</p>'
    if instruction:
        sentence = f'<p class="instruction">{_text(instruction)}</p>'
    else:
        sentence = f'<p class="instruction empty">{_text(NO_INSTRUCTION_PLACEHOLDER)}</p>'
    return (
        f'<section class="step" data-ordinal="{ordinal}"{hidden}>'
        f'<div class="frame">{frame}</div>'
        f"{sentence}"
        "</section>"
    )


def _nav(step: int, total: int) -> str:
    prev_disabled = " disabled" if step <= 1 else ""
    next_disabled = " disabled" if step >= total else ""
    return (
        "<nav>"
        f'<button id="prev" type="button" aria-label="Previous step"{prev_disabled}>&#8592;</button>'
        f'<span id="progress" aria-live="polite">{step} / {total}</span>'
        f'<button id="next" type="button" aria-label="Next step"{next_disabled}>&#8594;</button>'
        "</nav>"
    )


def render_guide_page(document: GuideDocument, step: int) -> str:
    """The whole page for one guide, with `step` already selected server-side.

    `step` is clamped here as well as by the caller, so this function cannot be made to
    render a hidden-everything page by a bad argument.
    """
    total = len(document.steps)
    active = clamp_step(step, total)
    masthead = (
        '<header class="masthead">'
        f"<h1>{_text(document.source_filename)}</h1>"
        f"<p>Assembly guide &middot; {total} step{'' if total == 1 else 's'}</p>"
        "</header>"
    )
    if total == 0:
        # A real case, not a defensive branch: `GuideDocument` permits an empty step
        # tuple, and a published version minted before a re-run can carry one.
        body = (
            f"{masthead}"
            f'<main id="player" data-total="0" data-step="1">'
            f'<div class="empty-guide"><p>{_text(NO_STEPS_BODY)}</p></div>'
            "</main>"
        )
        return _document_shell(document.source_filename, body)

    sections = "".join(
        _step_section(
            each.ordinal, each.instruction, each.image_urls, active=each.ordinal == active
        )
        for each in document.steps
    )
    body = (
        f"{masthead}"
        f'<main id="player" data-total="{total}" data-step="{active}">{sections}</main>'
        f"{_nav(active, total)}"
        f"<script>{_JS}</script>"
    )
    return _document_shell(document.source_filename, body)


def render_not_found_page() -> str:
    """The 404 page. Identical for every reason a guide is not servable."""
    body = (
        '<header class="masthead"><h1>Not found</h1></header>'
        f'<main><div class="empty-guide"><p>{_text(NOT_FOUND_BODY)}</p></div></main>'
    )
    return _document_shell("Not found", body)


def _csp_hash(source: str) -> str:
    """The CSP hash-source for an inline element whose body is exactly `source`.

    A browser hashes the UTF-8 bytes between the tags, with nothing trimmed, so this
    takes the same constant the renderer interpolates. Computed at import because `_CSS`
    and `_JS` are module constants: there is no per-request work here and no nonce to
    plumb through a response.
    """
    digest = hashlib.sha256(source.encode("utf-8")).digest()
    return "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"


#: The policy both pages carry, on the 200 and on the 404 alike.
#:
#: **Defence in depth, not a fix for a known hole.** `_text` is the single funnel every
#: attacker-derived string goes through and the M4 sweep could not break it. The policy
#: is here because this origin also serves `/docs`, `/openapi.json`, `POST /guides` and
#: `/blobs/{key}`, and because this project's history is seven audits and eleven
#: instances of one guard trusted because the reasoning said it held -- so the second
#: layer is the cheap one to have.
#:
#: **Exact hashes, no `unsafe-inline` and no nonce.** `_CSS` and `_JS` are constants, so
#: the policy can name exactly those two bodies and nothing else. `default-src 'none'`
#: means a missed source is a blocked source; `img-src 'self'` is the one thing the page
#: actually loads (`/blobs/{key}`, same origin). `frame-ancestors 'none'` is what closes
#: clickjacking, and `X-Frame-Options: DENY` from the middleware in `main.py` says the
#: same thing to a browser too old to read this.
#:
#: **An edit to `_CSS` or `_JS` that forgets this is a red test, not a blank page.**
#: `test_player_page.py` extracts the inline bodies out of the rendered output and
#: recomputes their hashes, because a policy asserted only to be *present* is the
#: eleventh instance of the defect above.
CONTENT_SECURITY_POLICY: Final = "; ".join(
    (
        "default-src 'none'",
        "img-src 'self'",
        f"style-src {_csp_hash(_CSS)}",
        f"script-src {_csp_hash(_JS)}",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    )
)
