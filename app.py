"""
FLEXX CLOUD - Premium bot hosting panel

* Users sign up / log in with email + password (or Google, or a registration code).
* Nothing works without being logged in: the landing page asks to sign up on every click.
* Admin signs in at  /flexx  with a PIN (default 2468) and creates the codes.
* Every code is a "panel" with limits set by the admin:
    - how many servers (bots) the panel may own / run
    - RAM / Disk / CPU limits, validity (days), suspend / resume ...
* Landing page content (brand, plans, links, announcement) is editable from admin.

Run:  python app.py        (single process - scripts are tracked in memory)
"""
import os
import subprocess
import sys


def _ensure_deps():
    """Install any missing package before the real imports below run.

    start.sh always does `pip install -r requirements.txt` before launching
    app.py, so running it via start.sh "works". But a lot of hosts/panels let
    you pick a start command like `python app.py` directly and skip start.sh
    entirely - on a fresh install with nothing pre-installed, the very first
    `import psutil`/`import flask` line then crashes with ModuleNotFoundError
    before a single line of FLEXX's own code runs. From the outside that just
    looks like "app.py doesn't work". This makes app.py self-sufficient no
    matter how it is launched."""
    import importlib.util

    def _missing(mods):
        return sorted({pip for mod, pip in mods.items() if importlib.util.find_spec(mod) is None})

    def _install(pkgs):
        if not pkgs:
            return True
        print('[FLEXX] missing package(s): %s - installing now...' % ', '.join(pkgs))
        base = [sys.executable, '-m', 'pip', 'install', '-q']
        # Try a few install strategies in order - different hosts lock pip
        # down in different ways (PEP 668 "externally managed" envs, no
        # root, offline mirrors, etc.).
        attempts = [base + pkgs,
                    base + ['--break-system-packages'] + pkgs,
                    base + ['--user'] + pkgs,
                    base + ['--user', '--break-system-packages'] + pkgs]
        for cmd in attempts:
            try:
                subprocess.check_call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                print('[FLEXX] install done: %s' % ', '.join(pkgs))
                importlib.invalidate_caches()
                return True
            except Exception:  # noqa
                continue
        return False

    required = {'flask': 'Flask', 'werkzeug': 'Flask', 'psutil': 'psutil', 'requests': 'requests'}
    optional = {'waitress': 'waitress'}  # nice-to-have; app.py already falls back to Flask's own server

    if not _install(_missing(required)):
        missing = _missing(required)
        print('[FLEXX] could not auto-install required package(s): %s' % ', '.join(missing))
        print('[FLEXX] run this yourself, then start the app again:')
        print('        %s -m pip install %s' % (sys.executable, ' '.join(missing)))
        sys.exit(1)

    if not _install(_missing(optional)):
        print('[FLEXX] optional package waitress could not be installed - '
              'continuing with the built-in Flask server (still works, just not as fast under load).')


_ensure_deps()

import ast
import atexit
import hmac
import io
import json
import logging
import re
import secrets
import shutil
import signal
import string
import threading
import time
import traceback
import uuid
import zipfile
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from urllib.parse import quote

import psutil
import requests
from flask import (Flask, jsonify, make_response, redirect, render_template, request,
                   send_file, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE_DIR, 'data.json')
OLD_USERS_FILE = os.path.join(BASE_DIR, 'users.json')
BOTS_DIR = os.path.join(BASE_DIR, 'bots')
SECRET_FILE = os.path.join(BASE_DIR, '.secret_key')
LOG_FILE = os.path.join(BASE_DIR, 'error.log')
DEFAULT_ADMIN_PIN = os.environ.get('FLEXX_ADMIN_PIN', '2468')
MB = 1024 * 1024

os.makedirs(BOTS_DIR, exist_ok=True)

# Any unhandled exception gets written here. debug=False hides the traceback
# from the browser (correct - you don't want to leak source code/paths
# publicly) but Flask was not writing it anywhere either, so a 500 was
# invisible. Now: check error.log next to app.py whenever something breaks.
_log_handler = RotatingFileHandler(LOG_FILE, maxBytes=2 * MB, backupCount=3, encoding='utf-8')
_log_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
logging.getLogger('flexx').addHandler(_log_handler)
logging.getLogger('flexx').setLevel(logging.INFO)
for _st in (sys.stdout, sys.stderr):
    try:
        _st.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

LOG = logging.getLogger('flexx')

app = Flask(__name__)

# ---------------------------------------------------------------------------
# Embedded HTML templates (single-file mode: no templates/ folder needed)
# ---------------------------------------------------------------------------
EMBEDDED_TEMPLATES = {
    '_auth.html': r'''<style>
.authbox{width:100%}
.atabs{display:grid;grid-template-columns:1fr 1fr;gap:4px;padding:5px;border-radius:18px;background:rgba(255,255,255,.05);border:1px solid var(--line);margin-bottom:20px;position:relative}
.atabs button{padding:.7rem .5rem;border:0;border-radius:14px;background:transparent;color:var(--muted);font-weight:700;font-size:.86rem;transition:.25s;display:flex;align-items:center;justify-content:center;gap:.5rem}
.atabs button.on{background:var(--grad);color:#1e1033;box-shadow:0 8px 22px rgba(139,92,246,.4)}
.apane{display:none;animation:rise .45s cubic-bezier(.2,.8,.2,1) both}.apane.on{display:block}
.pw-wrap{position:relative}.pw-wrap .input{padding-right:3rem}
.pw-eye{position:absolute;right:6px;top:50%;transform:translateY(-50%);width:36px;height:36px;border-radius:11px;border:0;background:transparent;color:var(--faint);display:grid;place-items:center}
.pw-eye:hover{color:#fff}
.pw-meter{display:grid;grid-template-columns:repeat(4,1fr);gap:5px;margin-top:8px}
.pw-meter i{height:4px;border-radius:4px;background:rgba(255,255,255,.1);transition:.3s}
.pw-meter[data-s="1"] i:nth-child(-n+1){background:#fb7185}
.pw-meter[data-s="2"] i:nth-child(-n+2){background:#d946ef}
.pw-meter[data-s="3"] i:nth-child(-n+3){background:#a3e635}
.pw-meter[data-s="4"] i{background:#4ade80}
.pw-hint{font-size:.7rem;color:var(--faint);margin-top:5px}
.adiv{display:flex;align-items:center;gap:12px;margin:18px 0 14px;font-size:.72rem;color:var(--faint);text-transform:uppercase;letter-spacing:.1em}
.adiv::before,.adiv::after{content:"";height:1px;flex:1;background:var(--line)}
.aalt{display:grid;gap:10px}
.aerr{display:none;align-items:center;gap:.6rem;padding:.7rem .9rem;margin-bottom:14px;border-radius:14px;font-size:.82rem;color:#fda4af;background:rgba(251,113,133,.1);border:1px solid rgba(251,113,133,.35)}
.aerr.on{display:flex}
.gwrap{display:flex;justify-content:center;min-height:44px}
@media(max-height:820px),(max-width:480px){
  .authbox .field{margin-bottom:9px}.authbox .field>label{display:none}
  .authbox .input{padding:.62rem .9rem;padding-left:2.7rem;font-size:.86rem}
  .authbox .atabs{margin-bottom:12px}.authbox .atabs button{padding:.55rem .4rem;font-size:.82rem}
  .authbox .perks,.authbox .pw-hint{display:none}.authbox .pw-meter{margin-top:6px}
  .authbox .adiv{margin:10px 0 8px}.authbox .aalt{gap:8px}
  .authbox .btn-block{padding:.7rem!important;font-size:.88rem!important}
  .authbox p.mt2{margin-top:8px}
}
.perks{display:flex;gap:8px;flex-wrap:wrap;justify-content:center;margin:0 0 18px}
.perks span{font-size:.7rem;color:var(--muted);padding:.28rem .65rem;border-radius:999px;border:1px solid var(--line);background:rgba(255,255,255,.03)}
.perks i{color:var(--ok);margin-right:5px}
</style>
<div class="authbox" id="authBox">
  <div class="atabs" id="aTabs">
    <button type="button" data-t="login" class="on"><i class="fas fa-right-to-bracket"></i> Log in</button>
    <button type="button" data-t="signup"><i class="fas fa-user-plus"></i> Sign up</button>
  </div>
  <div class="aerr" id="aErr"><i class="fas fa-triangle-exclamation"></i><span id="aErrT"></span></div>

  <!-- LOGIN -->
  <form class="apane on" id="p-login" autocomplete="on" novalidate>
    <div class="field"><label>EMAIL</label><div class="input-ico"><i class="fas fa-envelope"></i><input class="input" id="lEmail" type="email" name="email" autocomplete="username" placeholder="you@example.com" inputmode="email"></div></div>
    <div class="field"><label>PASSWORD</label><div class="input-ico pw-wrap"><i class="fas fa-lock"></i><input class="input" id="lPw" type="password" name="password" autocomplete="current-password" placeholder="Your password"><button class="pw-eye" type="button" data-eye="lPw" aria-label="Show password"><i class="fas fa-eye"></i></button></div></div>
    <button class="btn btn-primary btn-block" id="lBtn" type="submit" style="padding:.95rem;font-size:.95rem;border-radius:16px"><i class="fas fa-right-to-bracket"></i> Log in</button>
    <p class="small muted center mt2">New here? <a href="#" data-go="signup" style="color:var(--ice);font-weight:700">Create a free account</a></p>
  </form>

  <!-- SIGN UP -->
  <form class="apane" id="p-signup" autocomplete="on" novalidate>
    <div class="perks"><span><i class="fas fa-check"></i>Free account</span><span><i class="fas fa-check"></i>Wallet &amp; add money</span><span><i class="fas fa-check"></i>Instant plans</span></div>
    <div class="field"><label>FULL NAME</label><div class="input-ico"><i class="fas fa-user"></i><input class="input" id="sName" name="name" autocomplete="name" placeholder="Your name" maxlength="40"></div></div>
    <div class="field"><label>EMAIL</label><div class="input-ico"><i class="fas fa-envelope"></i><input class="input" id="sEmail" type="email" name="email" autocomplete="email" placeholder="you@example.com" inputmode="email"></div></div>
    <div class="field"><label>PASSWORD</label><div class="input-ico pw-wrap"><i class="fas fa-lock"></i><input class="input" id="sPw" type="password" name="password" autocomplete="new-password" placeholder="At least 6 characters"><button class="pw-eye" type="button" data-eye="sPw" aria-label="Show password"><i class="fas fa-eye"></i></button></div>
      <div class="pw-meter" id="pwMeter" data-s="0"><i></i><i></i><i></i><i></i></div><div class="pw-hint" id="pwHint">Use 8+ characters with letters, numbers &amp; symbols.</div></div>
    <button class="btn btn-primary btn-block" id="sBtn" type="submit" style="padding:.95rem;font-size:.95rem;border-radius:16px"><i class="fas fa-rocket"></i> Create my account</button>
    <p class="small muted center mt2">Already have an account? <a href="#" data-go="login" style="color:var(--ice);font-weight:700">Log in</a></p>
  </form>

  <div class="adiv" id="aDiv">or continue with</div>
  <div class="aalt">
    {% if google_client_id %}<div class="gwrap" id="gBtnAuth"></div>{% endif %}
    <button type="button" class="btn btn-block" id="codeToggle"><i class="fas fa-ticket"></i> Use a registration code</button>
    <form class="apane" id="p-code" autocomplete="off" novalidate style="margin-top:2px">
      <div class="field" style="margin-bottom:10px"><div class="input-ico"><i class="fas fa-key"></i><input class="input mono" id="cCode" placeholder="FLEXX-XXXX-XXXX" maxlength="20" spellcheck="false" autocapitalize="characters" style="letter-spacing:.12em;font-weight:600;text-transform:uppercase"></div></div>
      <button class="btn btn-ok btn-block" id="cBtnAuth" type="submit"><i class="fas fa-unlock"></i> Open with code</button>
    </form>
  </div>
</div>
<script>
const FXAuth=(function(){
  const $=id=>document.getElementById(id);
  let tab='login',busy=false,gReady=false;
  function err(m){const e=$('aErr');$('aErrT').textContent=m||'';e.classList.toggle('on',!!m)}
  function set(t){
    tab=t;err('');
    document.querySelectorAll('#aTabs button').forEach(b=>b.classList.toggle('on',b.dataset.t===t));
    $('p-login').classList.toggle('on',t==='login');$('p-signup').classList.toggle('on',t==='signup');
    const f=$(t==='login'?'lEmail':'sName');if(f&&window.__authFocus!==false)setTimeout(()=>f.focus({preventScroll:true}),60);
  }
  function score(p){let s=0;if(p.length>=6)s++;if(p.length>=10)s++;if(/[A-Z]/.test(p)&&/[a-z]/.test(p))s++;if(/\d/.test(p)&&/[^A-Za-z0-9]/.test(p))s++;return p.length?Math.max(1,Math.min(4,s)):0}
  async function send(url,body,btn,label){
    if(busy)return;busy=true;err('');const old=btn.innerHTML;btn.disabled=true;btn.innerHTML='<i class="fas fa-spinner fa-spin"></i> Please wait…';
    const j=await FX.api(url,{body,quiet:true});busy=false;
    if(j.status!=='success'){btn.disabled=false;btn.innerHTML=old;err(j.msg||'Something went wrong');return}
    btn.innerHTML='<i class="fas fa-circle-check"></i> Success';
    location.href=j.next||'/dashboard';
  }
  function init(o){
    o=o||{};window.__authFocus=o.focus;
    document.querySelectorAll('#aTabs button').forEach(b=>b.onclick=()=>set(b.dataset.t));
    document.querySelectorAll('[data-go]').forEach(a=>a.onclick=e=>{e.preventDefault();set(a.dataset.go)});
    document.querySelectorAll('[data-eye]').forEach(b=>b.onclick=()=>{const i=$(b.dataset.eye),s=i.type==='password';i.type=s?'text':'password';b.innerHTML='<i class="fas fa-eye'+(s?'-slash':'')+'"></i>'});
    $('p-login').onsubmit=e=>{e.preventDefault();const em=$('lEmail').value.trim(),pw=$('lPw').value;
      if(!em||!pw)return err('Enter your email and password.');send('/api/auth/login',{email:em,password:pw},$('lBtn'))};
    $('p-signup').onsubmit=e=>{e.preventDefault();const n=$('sName').value.trim(),em=$('sEmail').value.trim(),pw=$('sPw').value;
      if(n.length<2)return err('Please enter your name.');if(!/^\S+@\S+\.\S{2,}$/.test(em))return err('Please enter a valid email address.');
      if(pw.length<6)return err('Password must be at least 6 characters.');send('/api/auth/signup',{name:n,email:em,password:pw},$('sBtn'))};
    $('sPw').addEventListener('input',()=>{const s=score($('sPw').value);$('pwMeter').dataset.s=s;$('pwHint').textContent=['Use 8+ characters with letters, numbers & symbols.','Weak password','Okay — add more characters','Good password','Strong password'][s]});
    $('codeToggle').onclick=()=>{const p=$('p-code');p.classList.toggle('on');if(p.classList.contains('on'))setTimeout(()=>$('cCode').focus({preventScroll:true}),60)};
    const ce=$('cCode');
    ce.addEventListener('input',()=>{let v=ce.value.toUpperCase().replace(/[^A-Z0-9]/g,'');if(v.startsWith('FLEXX'))v=v.slice(5);v=v.slice(0,8);const p=['FLEXX'];if(v)p.push(v.slice(0,4));if(v.length>4)p.push(v.slice(4));ce.value=v?p.join('-'):''});
    $('p-code').onsubmit=e=>{e.preventDefault();if(!ce.value)return err('Enter your registration code.');send('/api/auth/code',{code:ce.value},$('cBtnAuth'))};
    set(o.tab||'login');
    if(o.code){$('p-code').classList.add('on');ce.value=o.code;ce.dispatchEvent(new Event('input'))}
    {% if google_client_id %}loadGoogle();{% endif %}
  }
  function loadGoogle(){
    if(gReady||!$('gBtnAuth'))return;gReady=true;
    const s=document.createElement('script');s.src='https://accounts.google.com/gsi/client';s.async=true;s.defer=true;
    s.onload=()=>{
      google.accounts.id.initialize({client_id:{{ google_client_id|tojson }},callback:async r=>{
        const j=await FX.api('/api/auth/google',{body:{credential:r.credential},quiet:true});
        if(j.status!=='success')return err(j.msg||'Google sign-in failed');location.href=j.next||'/dashboard'}});
      const w=Math.min(320,($('gBtnAuth').parentElement.clientWidth||320));
      google.accounts.id.renderButton($('gBtnAuth'),{theme:'filled_black',size:'large',shape:'pill',text:'continue_with',width:w});
    };
    document.head.appendChild(s);
  }
  return {init,set};
})();
</script>
''',
    '_theme.html': r'''<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Sora:wght@300;400;500;600;700;800&family=Hind+Siliguri:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.2/css/all.min.css">
<style>
/* =====================================================================
   FLEXX CLOUD — "Amethyst" premium violet & rose theme (shared by every page)
   ===================================================================== */
:root{
  --bg:#0b0f17; --bg-2:#111827; --ok-bg:rgba(74,222,128,.12); --ok-line:rgba(74,222,128,.32);
  --panel:linear-gradient(160deg,rgba(255,255,255,.075),rgba(255,255,255,.022));
  --line:rgba(255,255,255,.12); --line-2:rgba(167,139,250,.5);
  --text:#ffffff; --muted:#b9c4d6; --faint:#8f9bb0;
  --sky:#8b5cf6; --sky-2:#7c3aed; --cyan:#d946ef; --ice:#f5e8ff; --gold:#d946ef;
  --ok:#4ade80; --warn:#d946ef; --bad:#fb7185;
  --grad:linear-gradient(135deg,#f0abfc 0%,#a78bfa 55%,#8b5cf6 100%);
  --grad-text:linear-gradient(100deg,#ffffff 0%,#f5d0fe 26%,#e879f9 58%,#8b5cf6 100%);
  --shadow:0 24px 70px rgba(0,0,0,.5);
  --mono:'JetBrains Mono',ui-monospace,Menlo,Consolas,monospace;
}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth;overflow-x:hidden;max-width:100%}
body{background:var(--bg);color:var(--text);font-family:'Sora','Hind Siliguri',system-ui,-apple-system,'Segoe UI',sans-serif;font-size:14px;line-height:1.55;min-height:100vh;-webkit-font-smoothing:antialiased;overflow-x:hidden;max-width:100%}
body::before{content:"";position:fixed;inset:-12%;z-index:-2;pointer-events:none;
  background:
   radial-gradient(48rem 34rem at 88% -8%,rgba(139,92,246,.26),transparent 62%),
   radial-gradient(44rem 34rem at -12% 104%,rgba(244,63,94,.24),transparent 62%),
   radial-gradient(30rem 22rem at 50% 45%,rgba(217,70,239,.07),transparent 70%);
  animation:drift 20s ease-in-out infinite alternate}
@keyframes drift{to{transform:translate3d(-2%,2%,0) scale(1.07)}}
body::after{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;
  background-image:linear-gradient(rgba(167,139,250,.035) 1px,transparent 1px),linear-gradient(90deg,rgba(167,139,250,.035) 1px,transparent 1px);
  background-size:54px 54px;-webkit-mask-image:radial-gradient(ellipse at 50% 0%,#000,transparent 74%);mask-image:radial-gradient(ellipse at 50% 0%,#000,transparent 74%)}
a{color:inherit;text-decoration:none}
button{font-family:inherit;color:inherit;cursor:pointer}
::selection{background:rgba(139,92,246,.35)}
::-webkit-scrollbar{width:7px;height:7px}::-webkit-scrollbar-thumb{background:rgba(139,92,246,.3);border-radius:8px}::-webkit-scrollbar-track{background:transparent}
:focus-visible{outline:2px solid var(--sky);outline-offset:2px}

/* ---------- layout helpers ---------- */
.container{width:100%;max-width:1240px;margin:0 auto;padding:0 20px}
.flex{display:flex}.items-center{align-items:center}.justify-between{justify-content:space-between}.justify-center{justify-content:center}
.wrap{flex-wrap:wrap}.grow{flex:1 1 0;min-width:0}.col{flex-direction:column}
.gap1{gap:8px}.gap2{gap:12px}.gap3{gap:18px}.gap4{gap:28px}
.grid{display:grid;gap:16px}
.cols-2{grid-template-columns:repeat(2,minmax(0,1fr))}.cols-3{grid-template-columns:repeat(3,minmax(0,1fr))}.cols-4{grid-template-columns:repeat(4,minmax(0,1fr))}
.mt1{margin-top:8px}.mt2{margin-top:14px}.mt3{margin-top:22px}.mt4{margin-top:36px}.mb1{margin-bottom:8px}.mb2{margin-bottom:14px}.mb3{margin-bottom:22px}
.hide{display:none!important}.muted{color:var(--muted)}.faint{color:var(--faint)}.mono{font-family:var(--mono)}
.tiny{font-size:.72rem}.small{font-size:.82rem}.bold{font-weight:700}.center{text-align:center}.right{text-align:right}
.ellipsis{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.w-full{width:100%}
@media(max-width:900px){.cols-4{grid-template-columns:repeat(2,minmax(0,1fr))}.cols-3{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:600px){.cols-2,.cols-3,.cols-4{grid-template-columns:minmax(0,1fr)}.container{padding:0 14px}.cols-4.keep2,.cols-3.keep2{grid-template-columns:repeat(2,minmax(0,1fr))}}

/* ---------- surfaces ---------- */
.card{position:relative;border-radius:24px;padding:22px;background:var(--panel);border:1px solid transparent;
  -webkit-backdrop-filter:blur(22px) saturate(150%);backdrop-filter:blur(22px) saturate(150%);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.09),var(--shadow)}
.card::after{content:"";position:absolute;inset:0;border-radius:inherit;padding:1px;pointer-events:none;
  background:linear-gradient(155deg,rgba(167,139,250,.55),rgba(255,255,255,.04) 40%,rgba(139,92,246,.28));
  -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);-webkit-mask-composite:xor;mask-composite:exclude}
.card.lift{transition:transform .35s cubic-bezier(.2,.8,.2,1),box-shadow .35s}
.card.lift:hover{transform:translateY(-4px);box-shadow:inset 0 1px 0 rgba(255,255,255,.14),0 28px 80px rgba(0,0,0,.55),0 0 50px rgba(139,92,246,.18)}
.card-title{font-size:1rem;font-weight:700;display:flex;align-items:center;gap:.6rem}
.card-title i{color:var(--sky)}
.gtext{background:var(--grad-text);-webkit-background-clip:text;background-clip:text;color:transparent;-webkit-text-fill-color:transparent}
.sep{height:1px;background:var(--line);margin:16px 0}

/* ---------- brand / header ---------- */
.mark{width:42px;height:42px;border-radius:14px;flex:none;display:grid;place-items:center;color:#1e1033;font-size:1.05rem;background:var(--grad);
  box-shadow:0 0 28px rgba(139,92,246,.55),inset 0 1px 0 rgba(255,255,255,.6)}
.logo{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:block;max-width:100%;font-weight:800;letter-spacing:.09em;font-size:1.05rem;line-height:1.1;background:var(--grad-text);background-size:220% 100%;-webkit-background-clip:text;background-clip:text;color:transparent;-webkit-text-fill-color:transparent;animation:sheen 8s ease-in-out infinite}
@keyframes sheen{0%,100%{background-position:0 0}50%{background-position:100% 0}}
.topbar{position:sticky;top:12px;z-index:40;margin:12px auto 0;max-width:1240px;width:calc(100% - 28px);border-radius:24px;
  background:rgba(11,15,23,.96);-webkit-backdrop-filter:blur(22px) saturate(160%);backdrop-filter:blur(22px) saturate(160%);
  border:1px solid var(--line-2);box-shadow:0 18px 50px rgba(0,0,0,.5),inset 0 1px 0 rgba(255,255,255,.08);overflow:visible}
.topbar::before{content:"";position:absolute;left:-14px;right:-14px;top:-12px;height:12px;background:var(--bg);z-index:-1;pointer-events:none}
.topbar .in{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 16px;min-height:66px}
.topbar .in>a{min-width:0;flex-shrink:1}
.topbar .in>a>div{min-width:0;overflow:hidden}
.topbar .in>a .tiny{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.topbar .nav-cta{flex:none}
.iconbtn{width:42px;height:42px;border-radius:14px;display:grid;place-items:center;flex:none;background:rgba(255,255,255,.05);border:1px solid var(--line);transition:all .25s}
.iconbtn:hover{border-color:var(--sky);color:#e879f9;background:rgba(139,92,246,.1);box-shadow:0 0 22px rgba(139,92,246,.3)}
.iconbtn.danger:hover{border-color:var(--bad);color:var(--bad);background:rgba(251,113,133,.1);box-shadow:0 0 22px rgba(251,113,133,.25)}

@media(max-width:560px){
  .topbar{top:8px;margin-top:8px;width:calc(100% - 20px);border-radius:20px}
  .topbar::before{left:-10px;right:-10px;top:-8px;height:8px}
  .toasts{left:12px;right:12px;bottom:12px;max-width:none}.toast{min-width:0;max-width:none}
  .topbar .in{padding:8px 10px;gap:8px;min-height:60px}
  .topbar .in>a .tiny{display:none}
  .mark{width:38px;height:38px;border-radius:12px}
  .logo{font-size:.86rem;letter-spacing:.06em}
  .iconbtn{width:38px;height:38px;border-radius:12px}
  .card{padding:16px;border-radius:20px}
}
/* ---------- buttons ---------- */
.btn{display:inline-flex;align-items:center;justify-content:center;gap:.5rem;padding:.7rem 1.2rem;border-radius:14px;font-weight:600;font-size:.85rem;
  background:rgba(255,255,255,.06);border:1px solid var(--line);color:var(--text);transition:transform .2s,box-shadow .25s,filter .25s,background .25s,border-color .25s;white-space:nowrap}
.btn:hover{transform:translateY(-1px);border-color:var(--line-2);background:rgba(255,255,255,.09)}
.btn:active{transform:scale(.97)}
.btn[disabled]{opacity:.5;pointer-events:none}
.btn-primary{background:var(--grad);color:#1e1033;border:0;box-shadow:0 10px 30px rgba(139,92,246,.38),inset 0 1px 0 rgba(255,255,255,.55)}
.btn-primary:hover{background:var(--grad);filter:brightness(1.08);box-shadow:0 14px 40px rgba(139,92,246,.55),inset 0 1px 0 rgba(255,255,255,.55)}
.btn-ok{background:linear-gradient(135deg,#4ade80,#0d9488);border:0;color:#04170d;box-shadow:0 8px 24px rgba(74,222,128,.28)}
.btn-ok:hover{background:linear-gradient(135deg,#4ade80,#0d9488);filter:brightness(1.1)}
.btn-danger{background:linear-gradient(135deg,#fb7185,#e11d48);border:0;color:#fff;box-shadow:0 8px 24px rgba(244,63,94,.3)}
.btn-danger:hover{background:linear-gradient(135deg,#fb7185,#e11d48);filter:brightness(1.1)}
.btn-warn{background:linear-gradient(135deg,#f0abfc,#c026d3);border:0;color:#2a0a33;box-shadow:0 8px 24px rgba(217,70,239,.28)}
.btn-warn:hover{background:linear-gradient(135deg,#f0abfc,#c026d3);filter:brightness(1.08)}
.btn-ghost{background:transparent}
.btn-sm{padding:.45rem .8rem;font-size:.76rem;border-radius:11px}
.btn-block{width:100%}
.btn-xs{padding:.32rem .6rem;font-size:.7rem;border-radius:9px}

/* ---------- forms ---------- */
.field{margin-bottom:14px}
.field>label,.label{display:block;font-size:.72rem;color:var(--muted);margin-bottom:6px;font-weight:600;letter-spacing:.03em}
.input,.select,.textarea{width:100%;padding:.75rem .95rem;border-radius:14px;color:var(--text);font:inherit;font-size:.88rem;
  background:rgba(8,11,18,.62);border:1px solid rgba(167,139,250,.2);transition:border-color .25s,box-shadow .25s}
.input:focus,.select:focus,.textarea:focus{outline:none;border-color:var(--sky);box-shadow:0 0 0 3px rgba(139,92,246,.18)}
.input::placeholder,.textarea::placeholder{color:#6b778c}
.select option{background:#161e2e;color:var(--text)}
.textarea{resize:vertical;min-height:90px;font-family:var(--mono);font-size:.8rem}
.input-ico{position:relative}.input-ico>i{position:absolute;left:15px;top:50%;transform:translateY(-50%);color:#7d899e;transition:color .25s;pointer-events:none}
.input-ico .input{padding-left:2.8rem}.input-ico:focus-within>i{color:var(--sky)}
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:7px;border-radius:7px;background:linear-gradient(90deg,#e879f9,#d946ef 60%,#fb7185);outline:none}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:20px;height:20px;border-radius:50%;background:#fff;border:3px solid var(--sky);cursor:pointer;box-shadow:0 0 14px rgba(139,92,246,.7)}
input[type=range]::-moz-range-thumb{width:16px;height:16px;border-radius:50%;background:#fff;border:3px solid var(--sky);cursor:pointer}
.switch{position:relative;display:inline-block;width:46px;height:26px;flex:none}
.switch input{opacity:0;width:0;height:0}
.switch span{position:absolute;inset:0;border-radius:26px;background:rgba(255,255,255,.1);border:1px solid var(--line);transition:.25s;cursor:pointer}
.switch span::before{content:"";position:absolute;left:3px;top:3px;width:18px;height:18px;border-radius:50%;background:#d1d9e6;transition:.25s}
.switch input:checked+span{background:var(--grad);border-color:transparent}
.switch input:checked+span::before{transform:translateX(20px);background:#fff}
.setting-row{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:12px 0;border-bottom:1px solid var(--line)}
.setting-row:last-child{border-bottom:0}

/* ---------- chips / badges / bars ---------- */
.chip{display:inline-flex;align-items:center;gap:.5rem;padding:.42rem .8rem;border-radius:999px;font-size:.74rem;color:var(--muted);background:rgba(255,255,255,.045);border:1px solid var(--line)}
.chip i{color:var(--sky)}.chip b{color:var(--text);font-weight:600}
.badge{display:inline-flex;align-items:center;gap:.4rem;padding:.2rem .6rem;border-radius:999px;font-size:.68rem;font-weight:700;letter-spacing:.05em;text-transform:uppercase;border:1px solid transparent}
.badge::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.b-ok{color:#86efac;background:var(--ok-bg);border-color:var(--ok-line)}
.b-bad{color:#fda4af;background:rgba(251,113,133,.12);border-color:rgba(251,113,133,.3)}
.b-warn{color:#f0abfc;background:rgba(217,70,239,.12);border-color:rgba(217,70,239,.3)}
.b-info{color:#e879f9;background:rgba(139,92,246,.12);border-color:rgba(139,92,246,.3)}
.b-mute{color:#d1d9e6;background:rgba(148,163,184,.1);border-color:rgba(148,163,184,.25)}
.b-ok.live::before{animation:blink 1.4s infinite}
@keyframes blink{50%{opacity:.25}}
.bar{height:7px;border-radius:7px;background:rgba(255,255,255,.07);overflow:hidden}
.bar>i{display:block;height:100%;border-radius:7px;background:var(--grad);box-shadow:0 0 14px rgba(139,92,246,.6);transition:width .6s cubic-bezier(.2,.8,.2,1)}
.bar.warn>i{background:linear-gradient(90deg,#f0abfc,#c026d3)}.bar.bad>i{background:linear-gradient(90deg,#fb7185,#e11d48)}
.kpi{display:flex;align-items:center;gap:14px}
.kpi .ico{width:46px;height:46px;border-radius:15px;display:grid;place-items:center;font-size:1.1rem;color:var(--sky);background:linear-gradient(145deg,rgba(217,70,239,.2),rgba(244,63,94,.1));box-shadow:inset 0 0 0 1px rgba(167,139,250,.28)}
.kpi .n{font-size:1.65rem;font-weight:800;line-height:1.1}.kpi .l{font-size:.74rem;color:var(--muted)}

/* ---------- tabs ---------- */
.tabs{display:flex;gap:6px;padding:6px;border-radius:20px;overflow-x:auto;white-space:nowrap;background:rgba(255,255,255,.04);border:1px solid var(--line);scrollbar-width:none}
.tabs::-webkit-scrollbar{display:none}
.tabs button{flex:none;display:inline-flex;align-items:center;gap:.5rem;padding:.65rem 1.05rem;border-radius:15px;font-size:.82rem;font-weight:600;border:0;background:transparent;color:var(--muted);transition:all .25s}
.tabs button:hover{color:#fff;background:rgba(255,255,255,.06)}
.tabs button.on{color:#1e1033;background:var(--grad);box-shadow:0 8px 22px rgba(139,92,246,.4)}
@media(max-width:600px){.tabs{gap:2px;padding:5px}.tabs button{flex:1 1 0;flex-direction:column;gap:.25rem;padding:.55rem .2rem;font-size:.64rem}.tabs button i{font-size:1rem}}

/* ---------- tables / lists ---------- */
.tbl{width:100%;border-collapse:collapse;font-size:.84rem}
.tbl td,.tbl th{padding:11px 12px;text-align:left;border-bottom:1px solid var(--line)}
.tbl th{font-size:.68rem;text-transform:uppercase;letter-spacing:.07em;color:var(--muted);font-weight:600}
.tbl tr:last-child td{border-bottom:0}
.tbl tbody tr{transition:background .2s}.tbl tbody tr:hover{background:rgba(139,92,246,.06)}
.tbl .clickable{cursor:pointer}

/* ---------- console ---------- */
.console{background:rgba(6,9,15,.9);border:1px solid var(--line);border-radius:20px;font-family:var(--mono);font-size:.78rem;line-height:1.6;color:#e8eef8;
  padding:16px 18px;height:430px;overflow-y:auto;white-space:pre-wrap;word-break:break-word;box-shadow:inset 0 0 70px rgba(139,92,246,.06),0 14px 40px rgba(0,0,0,.4)}
.console .cmd{color:#d946ef}.console .sys{color:#e879f9}.console .errl{color:#fda4af}
.console.mini{height:190px;font-size:.72rem;border-radius:16px}

/* ---------- menu (3-dot) ---------- */
.menu{position:relative}
.menu-panel{position:absolute;right:0;top:calc(100% + 10px);min-width:210px;padding:8px;z-index:80;border-radius:20px;background:linear-gradient(170deg,rgba(22,30,46,.98),rgba(11,15,23,.99));
  border:1px solid var(--line-2);box-shadow:0 30px 80px rgba(0,0,0,.7),0 0 50px rgba(139,92,246,.14);opacity:0;visibility:hidden;transform:translateY(-6px) scale(.98);transform-origin:top right;transition:.22s}
.menu-panel.open{opacity:1;visibility:visible;transform:none}
.menu-item{display:flex;align-items:center;gap:.7rem;width:100%;text-align:left;padding:.6rem .75rem;border-radius:13px;font-size:.82rem;background:transparent;border:0;color:var(--text);transition:.2s}
.menu-item i{width:18px;text-align:center;color:var(--sky)}
.menu-item:hover{background:rgba(139,92,246,.12)}
.menu-item.danger i{color:var(--bad)}.menu-item.danger:hover{background:rgba(251,113,133,.12)}

/* ---------- modal / toast ---------- */
.overlay{position:fixed;inset:0;z-index:200;display:flex;align-items:center;justify-content:center;padding:16px;background:rgba(1,5,12,.72);-webkit-backdrop-filter:blur(8px);backdrop-filter:blur(8px);animation:fade .2s}
@keyframes fade{from{opacity:0}}
.modal{width:100%;max-width:520px;max-height:92vh;display:flex;flex-direction:column;border-radius:26px;background:linear-gradient(170deg,rgba(26,35,52,.98),rgba(12,16,25,.99));
  border:1px solid var(--line-2);box-shadow:0 40px 120px rgba(0,0,0,.75),0 0 80px rgba(139,92,246,.12);animation:pop .3s cubic-bezier(.2,.9,.3,1.2)}
.modal.wide{max-width:820px}.modal.xl{max-width:1000px}
@keyframes pop{from{opacity:0;transform:translateY(14px) scale(.96)}}
.modal-head{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:18px 22px;border-bottom:1px solid var(--line);font-weight:700}
.modal-body{padding:20px 22px;overflow-y:auto}
.modal-foot{display:flex;justify-content:flex-end;gap:10px;padding:14px 22px;border-top:1px solid var(--line);flex-wrap:wrap}
.toasts{position:fixed;right:16px;bottom:16px;z-index:300;display:flex;flex-direction:column;gap:10px;max-width:calc(100vw - 32px)}
.toast{display:flex;align-items:center;gap:12px;min-width:260px;max-width:400px;padding:13px 16px;border-radius:16px;font-size:.84rem;background:rgba(15,21,32,.96);border:1px solid var(--line-2);
  border-left:4px solid var(--sky);-webkit-backdrop-filter:blur(16px);backdrop-filter:blur(16px);box-shadow:0 14px 44px rgba(0,0,0,.55);animation:tin .35s cubic-bezier(.2,.9,.3,1.1)}
.toast.success{border-left-color:var(--ok)}.toast.success i{color:var(--ok)}
.toast.error{border-left-color:var(--bad)}.toast.error i{color:var(--bad)}
.toast.warning{border-left-color:var(--warn)}.toast.warning i{color:var(--warn)}.toast.info i{color:var(--sky)}
.toast.out{animation:tout .3s forwards}
@keyframes tin{from{transform:translateX(60px);opacity:0}}@keyframes tout{to{transform:translateX(60px);opacity:0}}
.spinner{width:16px;height:16px;border:2.5px solid rgba(167,139,250,.25);border-top-color:var(--sky);border-radius:50%;animation:spin .8s linear infinite;flex:none}
@keyframes spin{to{transform:rotate(360deg)}}
.alert{display:flex;gap:.6rem;align-items:center;padding:.8rem 1rem;margin-bottom:1rem;border-radius:14px;font-size:.84rem}
.alert.bad{color:#fda4af;background:rgba(251,113,133,.1);border:1px solid rgba(251,113,133,.35)}
.alert.info{color:#f3e8ff;background:rgba(139,92,246,.1);border:1px solid rgba(139,92,246,.35)}
.alert.warn{color:#f0abfc;background:rgba(217,70,239,.1);border:1px solid rgba(217,70,239,.35)}
.empty{padding:34px 16px;text-align:center;color:var(--faint)}.empty i{font-size:2rem;display:block;margin-bottom:10px;opacity:.5}

/* ---------- auth card & splash ---------- */
.auth-wrap{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px}
.auth{width:100%;max-width:440px;padding:2.4rem 2rem;border-radius:34px;position:relative;
  background:linear-gradient(160deg,rgba(255,255,255,.09),rgba(255,255,255,.02));-webkit-backdrop-filter:blur(28px) saturate(160%);backdrop-filter:blur(28px) saturate(160%);
  border:1px solid var(--line-2);box-shadow:0 40px 110px rgba(0,0,0,.7),0 0 90px rgba(139,92,246,.14),inset 0 1px 0 rgba(255,255,255,.12)}
.rise{animation:rise .8s cubic-bezier(.2,.8,.2,1) both}
@keyframes rise{from{opacity:0;transform:translateY(18px)}to{opacity:1;transform:none}}
#splash{position:fixed;inset:0;z-index:9999;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:1rem;background:radial-gradient(40rem 30rem at 50% 40%,rgba(139,92,246,.2),transparent 65%),#0b0f17;transition:opacity .5s,visibility .5s}
#splash.hide{opacity:0;visibility:hidden;display:flex!important}
#splash .m{width:74px;height:74px;border-radius:26px;display:grid;place-items:center;font-size:1.9rem;color:#1e1033;background:var(--grad);box-shadow:0 0 70px rgba(139,92,246,.7);animation:pulse 1.6s ease-in-out infinite}
#splash .n{font-weight:800;letter-spacing:.24em;font-size:1.05rem}
#splash .b{width:160px;height:3px;border-radius:3px;background:rgba(167,139,250,.15);overflow:hidden}
#splash .b span{display:block;height:100%;width:40%;border-radius:3px;background:var(--grad);animation:bar 1.2s ease-in-out infinite}
@keyframes pulse{50%{transform:scale(1.08);box-shadow:0 0 100px rgba(217,70,239,.85)}}
@keyframes bar{0%{transform:translateX(-120%)}100%{transform:translateX(330%)}}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}

/* ---------- full-screen ban takeover (file-theft auto-ban etc.) ---------- */
.ban-screen{position:fixed;inset:0;z-index:99999;display:flex;align-items:center;justify-content:center;padding:20px;
  background:radial-gradient(60rem 40rem at 50% -10%,rgba(251,113,133,.22),transparent 60%),rgba(6,4,7,.94);
  -webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px);animation:banIn .35s ease both}
@keyframes banIn{from{opacity:0}to{opacity:1}}
.ban-card{max-width:480px;width:100%;text-align:center;border-radius:28px;padding:38px 30px 32px;
  background:linear-gradient(165deg,rgba(40,10,16,.9),rgba(20,6,10,.92));
  border:1px solid rgba(251,113,133,.45);box-shadow:0 30px 90px rgba(0,0,0,.65),0 0 0 1px rgba(251,113,133,.08) inset;
  animation:banPop .45s cubic-bezier(.2,1.4,.4,1) both}
@keyframes banPop{from{transform:scale(.88);opacity:0}to{transform:scale(1);opacity:1}}
.ban-icon{width:84px;height:84px;margin:0 auto 18px;border-radius:50%;display:flex;align-items:center;justify-content:center;
  font-size:2.3rem;color:#fff;background:linear-gradient(135deg,#fb7185,#e11d48);
  box-shadow:0 0 0 8px rgba(251,113,133,.14),0 14px 34px rgba(225,29,72,.45);animation:banPulse 1.8s ease-in-out infinite}
@keyframes banPulse{0%,100%{box-shadow:0 0 0 8px rgba(251,113,133,.14),0 14px 34px rgba(225,29,72,.45)}50%{box-shadow:0 0 0 14px rgba(251,113,133,.05),0 14px 34px rgba(225,29,72,.6)}}
.ban-card h1{font-size:1.9rem;font-weight:800;letter-spacing:.02em;color:#fecdd3;text-shadow:0 2px 18px rgba(225,29,72,.5);margin-bottom:6px}
.ban-card .ban-sub{font-size:.92rem;color:#fda4af;font-weight:600;margin-bottom:18px}
.ban-card .ban-why{font-size:.86rem;line-height:1.6;color:#f1d7da;background:rgba(251,113,133,.1);border:1px solid rgba(251,113,133,.25);
  border-radius:14px;padding:14px 16px;text-align:left;margin-bottom:22px}
.ban-card .ban-why b{color:#fecdd3}
.ban-card .btn{width:100%}
</style>
<script>
/* ---- splash ---- */
(function(){
  var s=document.createElement('div');s.id='splash';
  s.innerHTML='<div class="m"><i class="fas fa-cloud"></i></div><div class="n gtext"></div><div class="b"><span></span></div>';
  s.querySelector('.n').textContent={{ (site.brand if site else 'FLEXX CLOUD')|tojson }};
  document.documentElement.appendChild(s);
  var t0=Date.now();
  function done(){setTimeout(function(){s.classList.add('hide');setTimeout(function(){s.remove()},650)},Math.max(0,420-(Date.now()-t0)))}
  window.addEventListener('load',done);setTimeout(done,3500);
})();

/* ---- helpers ---- */
const FX = {
  esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))},
  async api(url,opt){
    opt=opt||{};
    const h={'X-FX':'1'};
    const init={method:opt.method||(opt.body?'POST':'GET'),headers:h,credentials:'same-origin'};
    if(opt.form){init.body=opt.form}
    else if(opt.body!==undefined){h['Content-Type']='application/json';init.body=JSON.stringify(opt.body)}
    try{
      const r=await fetch(url,init);
      let j;try{j=await r.json()}catch(e){j={status:'error',msg:'Unexpected server response ('+r.status+')'}}
      if(j.state==='banned'){FX.showBanScreen(j.ban_reason||j.msg);return j;}
      if(r.status===401&&j.auth===false&&!opt.quiet){location.href=opt.loginUrl||'/login';}
      if(r.status===403&&j.auth===false&&!opt.quiet){location.href=opt.loginUrl||'/login';}
      return j;
    }catch(e){return {status:'error',msg:'Connection failed'}}
  },
  /* Full-screen, non-dismissible takeover shown the instant the backend reports
     the account is banned (e.g. the file-theft auto-ban) - works mid-session,
     no page reload needed, and blocks every further action. */
  showBanScreen(reason){
    if(document.getElementById('banScreen'))return;
    document.querySelectorAll('.overlay').forEach(o=>o.remove());
    const d=document.createElement('div');d.id='banScreen';d.className='ban-screen';
    d.innerHTML='<div class="ban-card">'+
      '<div class="ban-icon"><i class="fas fa-ban"></i></div>'+
      '<h1>আপনাকে ব্যান করা হয়েছে</h1>'+
      '<div class="ban-sub">YOU HAVE BEEN BANNED</div>'+
      '<div class="ban-why"><b>কারণ:</b> এই হোস্টিং থেকে অন্য কোনো ইউজারের ফাইল চুরি/অ্যাক্সেস করার চেষ্টা সনাক্ত হয়েছে। '+
      'এই হোস্টিং থেকে কোনো ফাইল চুরি করা যাবে না।'+
      (reason?'<br><br><b>Detail:</b> '+FX.esc(reason):'')+'</div>'+
      '<a href="/login" class="btn btn-danger" style="background:linear-gradient(135deg,#fb7185,#e11d48);color:#fff;border:none"><i class="fas fa-circle-exclamation"></i> ঠিক আছে</a>'+
      '</div>';
    document.body.appendChild(d);
    document.body.style.overflow='hidden';
  },
  /* chunked, retrying, progress-aware upload (fixes "Connection failed") */
  async upload(files,o){
    o=o||{};files=[...files];
    const CH=8*1024*1024,PAR=4,sleep=ms=>new Promise(r=>setTimeout(r,ms));
    const sendChunk=(fd)=>new Promise(res=>{
      const x=new XMLHttpRequest();x.open('POST','/api/upload_chunk');x.setRequestHeader('X-FX','1');x.withCredentials=true;x.timeout=180000;
      x.onload=()=>{let j;try{j=JSON.parse(x.responseText)}catch(e){j={status:'error',msg:'Unexpected server response ('+x.status+')'}}j._http=x.status;res(j)};
      x.onerror=x.ontimeout=()=>res({status:'error',msg:'Connection failed',_net:true});
      x.send(fd);
    });
    const grand=files.reduce((s,f)=>s+f.size,0)||1;let sent=0,saved=0,fail=null,idx=0;
    async function one(f){
      const uid=Date.now().toString(36)+Math.random().toString(36).slice(2,10);
      let off=0;
      do{
        const end=Math.min(off+CH,f.size);
        let j;
        for(let a=0;a<5;a++){
          const fd=new FormData();
          fd.append('chunk',f.slice(off,end),'chunk');fd.append('name',f.name);fd.append('folder',o.folder||'');
          fd.append('server',o.server||'');fd.append('upload_id',uid);fd.append('offset',off);fd.append('total',f.size);
          j=await sendChunk(fd);
          if(j.status==='success')break;
          if(j.state==='banned'){FX.showBanScreen(j.ban_reason||j.msg);return j;}
          if(!j._net&&j._http&&j._http<500)return j;
          await sleep(500*(a+1));
        }
        if(j.status!=='success')return j;
        sent+=end-off;off=end;
        if(o.onProgress)o.onProgress(Math.min(100,Math.round(sent/grand*100)),f.name);
      }while(off<f.size);
      saved++;return {status:'success'};
    }
    async function worker(){while(!fail&&idx<files.length){const f=files[idx++];const j=await one(f);if(j.status!=='success'){fail=j;return}}}
    await Promise.all(Array.from({length:Math.min(PAR,files.length)||1},worker));
    return fail||{status:'success',saved};
  },
  toast(msg,type,ms){
    type=type||'info';ms=ms===undefined?3800:ms;
    let c=document.getElementById('toasts');
    if(!c){c=document.createElement('div');c.id='toasts';c.className='toasts';document.body.appendChild(c)}
    const ico={success:'fa-circle-check',error:'fa-circle-xmark',warning:'fa-triangle-exclamation',info:'fa-circle-info'}[type];
    const t=document.createElement('div');t.className='toast '+type;
    t.innerHTML='<i class="fas '+ico+'"></i><div class="grow">'+FX.esc(msg)+'</div>';
    c.appendChild(t);
    const kill=()=>{t.classList.add('out');setTimeout(()=>t.remove(),300)};
    t.onclick=kill;if(ms>0)setTimeout(kill,ms);
    return t;
  },
  modal(o){
    const ov=document.createElement('div');ov.className='overlay';
    ov.innerHTML='<div class="modal '+(o.size||'')+'"><div class="modal-head"><div>'+(o.title||'')+'</div><button class="iconbtn" style="width:34px;height:34px;border-radius:11px" data-x aria-label="Close"><i class="fas fa-xmark"></i></button></div><div class="modal-body"></div>'+(o.foot?'<div class="modal-foot"></div>':'')+'</div>';
    const body=ov.querySelector('.modal-body');
    if(typeof o.body==='string')body.innerHTML=o.body;else if(o.body)body.appendChild(o.body);
    if(o.foot){const f=ov.querySelector('.modal-foot');if(typeof o.foot==='string')f.innerHTML=o.foot;else f.appendChild(o.foot)}
    const close=()=>{ov.remove();document.removeEventListener('keydown',esc);if(o.onclose)o.onclose()};
    const esc=e=>{if(e.key==='Escape')close()};
    document.addEventListener('keydown',esc);
    ov.addEventListener('mousedown',e=>{if(e.target===ov&&!o.sticky)close()});
    ov.querySelector('[data-x]').onclick=close;
    document.body.appendChild(ov);
    return {el:ov,close,q:s=>ov.querySelector(s)};
  },
  confirm(o){
    return new Promise(res=>{
      const m=FX.modal({title:o.title||'Are you sure?',
        body:'<p class="muted" style="font-size:.9rem">'+(o.text||'')+'</p>',
        foot:'<button class="btn" data-no>Cancel</button><button class="btn '+(o.danger?'btn-danger':'btn-primary')+'" data-yes>'+FX.esc(o.ok||'Confirm')+'</button>',
        onclose:()=>res(false)});
      m.q('[data-no]').onclick=()=>m.close();
      m.q('[data-yes]').onclick=()=>{m.el.remove();res(true)};
    });
  },
  prompt(o){
    return new Promise(res=>{
      let done=false;
      const m=FX.modal({title:o.title||'Input',
        body:'<div class="field" style="margin:0"><label>'+FX.esc(o.label||'')+'</label><input class="input" data-v value="'+FX.esc(o.value||'')+'" placeholder="'+FX.esc(o.placeholder||'')+'"></div>',
        foot:'<button class="btn" data-no>Cancel</button><button class="btn btn-primary" data-yes>'+FX.esc(o.ok||'OK')+'</button>',
        onclose:()=>{if(!done)res(null)}});
      const inp=m.q('[data-v]');setTimeout(()=>{inp.focus();inp.select()},50);
      const go=()=>{done=true;const v=inp.value.trim();m.el.remove();res(v)};
      m.q('[data-no]').onclick=()=>m.close();m.q('[data-yes]').onclick=go;
      inp.addEventListener('keydown',e=>{if(e.key==='Enter')go()});
    });
  },
  async copy(text,msg){
    try{await navigator.clipboard.writeText(text)}catch(e){
      const t=document.createElement('textarea');t.value=text;t.style.position='fixed';t.style.opacity='0';document.body.appendChild(t);t.select();try{document.execCommand('copy')}catch(_){}t.remove();
    }
    FX.toast(msg||'Copied!','success',1800);
  },
  dur(s){s=Math.max(0,Math.floor(s));const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);
    if(d)return d+'d '+h+'h';if(h)return h+'h '+m+'m';if(m)return m+'m '+(s%60)+'s';return s+'s'},
  mb(v){v=Number(v)||0;return v>=1024?(v/1024).toFixed(v%1024?1:0)+' GB':Math.round(v)+' MB'},
  bytes(b){b=Number(b)||0;if(b<1024)return b+' B';if(b<1048576)return (b/1024).toFixed(1)+' KB';return (b/1048576).toFixed(1)+' MB'},
  menu(id,force){const m=document.getElementById(id);if(m)m.classList.toggle('open',force===undefined?!m.classList.contains('open'):force)},
};
document.addEventListener('click',e=>{document.querySelectorAll('.menu-panel.open').forEach(p=>{if(!p.parentElement.contains(e.target))p.classList.remove('open')})});
document.addEventListener('keydown',e=>{if(e.key==='Escape')document.querySelectorAll('.menu-panel.open').forEach(p=>p.classList.remove('open'))});
</script>
''',
    'admin.html': r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="robots" content="noindex,nofollow">
<title>Admin | {{ site.brand }}</title>
{% include '_theme.html' %}
<style>
.pgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:16px}
@media(max-width:420px){.pgrid{grid-template-columns:minmax(0,1fr)}}
.pc{display:flex;flex-direction:column;gap:14px;padding:20px}
.pc.dim{opacity:.72}
.codebox{display:flex;align-items:center;gap:8px;padding:9px 10px 9px 14px;border-radius:14px;background:rgba(8,11,18,.6);border:1px dashed var(--line-2)}
.codebox code{font-family:var(--mono);font-weight:700;letter-spacing:.1em;font-size:.95rem;color:#f3e8ff;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis}
.mini{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
.mini>div{padding:10px 12px;border-radius:14px;background:rgba(255,255,255,.035);border:1px solid var(--line)}
.mini .k{font-size:.62rem;color:var(--muted);text-transform:uppercase;letter-spacing:.06em;font-weight:600}
.mini .v{font-size:.82rem;font-weight:700;margin:2px 0 6px;white-space:nowrap}
.mini .bar{height:5px}
.pa{display:flex;gap:6px;flex-wrap:wrap}
.pa .btn{flex:1 1 auto}.pa .btn.ic{flex:0 0 auto}
.pill{display:inline-flex;align-items:center;gap:.4rem;padding:.4rem .85rem;border-radius:999px;font-size:.76rem;font-weight:600;border:1px solid var(--line);background:rgba(255,255,255,.04);cursor:pointer;transition:.2s;color:var(--muted)}
.pill:hover{color:#fff;border-color:var(--line-2)}.pill.on{color:#1e1033;background:var(--grad);border-color:transparent}
.plan-ed{padding:16px;border-radius:20px;background:rgba(255,255,255,.03);border:1px solid var(--line);position:relative}
.sys-bar{display:flex;flex-direction:column;gap:6px;min-width:120px}
.sys-bar .t{display:flex;justify-content:space-between;font-size:.7rem;color:var(--muted)}
.two{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media(max-width:560px){.two{grid-template-columns:1fr}}
.three{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
@media(max-width:560px){.three{grid-template-columns:1fr}}
#adminMenu{min-width:230px}
.rchart{display:flex;align-items:flex-end;gap:10px;height:170px;padding-top:10px}
.rchart .b{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;gap:6px;height:100%;min-width:0}
.rchart .b i{width:100%;max-width:46px;border-radius:10px 10px 4px 4px;background:var(--grad);min-height:4px;box-shadow:0 0 18px rgba(139,92,246,.35);transition:height .6s cubic-bezier(.2,.8,.2,1)}
.rchart .b span{font-size:.66rem;color:var(--muted)}.rchart .b em{font-style:normal;font-size:.64rem;color:var(--text);font-weight:700}
.mrow2{display:grid;grid-template-columns:1.1fr 1fr 1.3fr 90px 40px;gap:8px;align-items:center}
@media(max-width:640px){.mrow2{grid-template-columns:1fr 1fr}}
.mrow2 input[type=color]{width:100%;height:42px;padding:3px;border-radius:12px;border:1px solid var(--line);background:rgba(8,11,18,.6)}
#tabs{display:flex;flex-direction:column}
#tabs button.menu-item{justify-content:flex-start}
#tabs button.menu-item.on{color:#e879f9;background:rgba(139,92,246,.1)}
#tabs button.menu-item.on i{color:#e879f9}
</style>
</head>
<body>

<header class="topbar">
  <div class="in">
    <div class="flex items-center gap2" style="min-width:0">
      <span class="mark"><i class="fas fa-shield-halved"></i></span>
      <div><div class="logo">{{ site.brand }}</div><div class="tiny muted">Admin Control Panel</div></div>
    </div>
    <div class="flex items-center gap2">
      <div class="menu">
        <button class="iconbtn" onclick="FX.menu('adminMenu')" aria-label="Menu"><i class="fas fa-ellipsis-vertical"></i></button>
        <div class="menu-panel" id="adminMenu">
          <div id="tabs">
            <button data-t="dashboard" class="menu-item on"><i class="fas fa-gauge-high"></i> Dashboard</button>
            <button data-t="codes" class="menu-item"><i class="fas fa-ticket"></i> Codes</button>
            <button data-t="users" class="menu-item"><i class="fas fa-users"></i> Users</button>
            <button data-t="files" class="menu-item"><i class="fas fa-folder-tree"></i> All Files</button>
            <button data-t="banned" class="menu-item"><i class="fas fa-user-slash"></i> Banned <span id="bCnt" class="badge b-bad" style="padding:.05rem .45rem;display:none"></span></button>
            <button data-t="wallet" class="menu-item"><i class="fas fa-wallet"></i> Wallet</button>
            <button data-t="redeem" class="menu-item"><i class="fas fa-gift"></i> Redeem Codes</button>
            <button data-t="referrals" class="menu-item"><i class="fas fa-user-plus"></i> Referrals</button>
            <button data-t="site" class="menu-item"><i class="fas fa-palette"></i> Site &amp; Landing</button>
            <button data-t="manual" class="menu-item"><i class="fas fa-hand-holding-dollar"></i> Manual Pay <span id="mCnt" class="badge b-warn" style="padding:.05rem .45rem;display:none"></span></button>
            <button data-t="payments" class="menu-item"><i class="fas fa-credit-card"></i> Payments</button>
            <button data-t="security" class="menu-item"><i class="fas fa-lock"></i> Security &amp; API</button>
          </div>
          <div class="sep" style="margin:6px 4px"></div>
          <a href="/" target="_blank" class="menu-item"><i class="fas fa-arrow-up-right-from-square"></i> View site</a>
          <a href="/flexx/logout" class="menu-item danger"><i class="fas fa-right-from-bracket"></i> Logout</a>
        </div>
      </div>
    </div>
  </div>
</header>

<main class="container" style="padding-top:20px;padding-bottom:70px">

  <!-- Page title (updated on every navigation) -->
  <div class="flex items-center gap2" style="margin-bottom:4px">
    <div class="ico" style="color:var(--sky);font-size:1.2rem"><i id="pageIcon" class="fas fa-gauge-high"></i></div>
    <div style="min-width:0"><h1 id="pageTitle" style="font-size:1.25rem;font-weight:800;line-height:1.2;margin:0">Dashboard</h1><div id="pageSub" class="tiny muted">Overview of your panel</div></div>
  </div>

  <!-- ============ DASHBOARD (default) ============ -->
  <section id="t-dashboard" class="mt2">
  <div class="grid cols-4 keep2">
    <div class="card"><div class="kpi"><div class="ico"><i class="fas fa-ticket"></i></div><div><div class="n" id="kPanels">0</div><div class="l">Registration codes</div></div></div></div>
    <div class="card"><div class="kpi"><div class="ico" style="color:var(--ok)"><i class="fas fa-circle-check"></i></div><div><div class="n" id="kActive">0</div><div class="l">Active</div></div></div></div>
    <div class="card"><div class="kpi"><div class="ico" style="color:var(--warn)"><i class="fas fa-play"></i></div><div><div class="n" id="kRun">0</div><div class="l">Servers running</div></div></div></div>
    <div class="card"><div class="kpi"><div class="ico" style="color:var(--bad)"><i class="fas fa-hourglass-end"></i></div><div><div class="n" id="kExp">0</div><div class="l">Expired / suspended</div></div></div></div>
  </div>

  <div class="grid cols-4 keep2 mt2">
    <div class="card"><div class="kpi"><div class="ico" style="color:var(--ok)"><i class="fas fa-sack-dollar"></i></div><div><div class="n" id="rvToday">0</div><div class="l">Money in · today</div></div></div></div>
    <div class="card"><div class="kpi"><div class="ico"><i class="fas fa-calendar-week"></i></div><div><div class="n" id="rvWeek">0</div><div class="l">Last 7 days</div></div></div></div>
    <div class="card"><div class="kpi"><div class="ico"><i class="fas fa-coins"></i></div><div><div class="n" id="rvTotal">0</div><div class="l">Total received</div></div></div></div>
    <div class="card" style="cursor:pointer" onclick="navTo('manual')"><div class="kpi"><div class="ico" style="color:var(--warn)"><i class="fas fa-hourglass-half"></i></div><div><div class="n" id="rvPend">0</div><div class="l">Pending approvals</div></div></div></div>
  </div>

  <div class="grid cols-2 mt2">
    <div class="card">
      <div class="flex justify-between items-center mb2"><div class="card-title"><i class="fas fa-chart-column"></i> Money in — last 7 days</div><span class="chip"><i class="fas fa-users"></i> <b id="rvAcc">0</b> accounts</span></div>
      <div class="rchart" id="rvChart"></div>
      <div class="tiny faint mt2">Online + manual payments. Wallet-paid plans are not counted twice.</div>
    </div>
    <div class="card">
      <div class="card-title mb2"><i class="fas fa-bullhorn"></i> Broadcast notification</div>
      <p class="small muted mb2">Sends an in-app notification to every user's bell. Held in wallets: <b id="rvHeld">0</b></p>
      <div class="field"><textarea class="textarea" id="bcText" maxlength="220" placeholder="e.g. Eid offer: Premium plan 20% off today!" style="min-height:84px;font-family:inherit"></textarea></div>
      <button class="btn btn-primary" onclick="sendBroadcast()"><i class="fas fa-paper-plane"></i> Send to all users</button>
    </div>
  </div>

  <div class="card mt2" style="padding:16px 22px">
    <div class="flex wrap gap3 items-center justify-between">
      <div class="small bold"><i class="fas fa-server" style="color:var(--sky)"></i> Server load</div>
      <div class="flex gap3 wrap grow" style="justify-content:flex-end">
        <div class="sys-bar grow"><div class="t"><span>CPU</span><b id="sCpu">0%</b></div><div class="bar"><i id="bsCpu" style="width:0"></i></div></div>
        <div class="sys-bar grow"><div class="t"><span>RAM</span><b id="sRam">0%</b></div><div class="bar"><i id="bsRam" style="width:0"></i></div></div>
        <div class="sys-bar grow"><div class="t"><span>Disk</span><b id="sDisk">0%</b></div><div class="bar"><i id="bsDisk" style="width:0"></i></div></div>
      </div>
    </div>
  </div>
  </section>

  <!-- ============ CODES ============ -->
  <section id="t-codes" class="mt2 hide">
    <div class="flex wrap gap2 items-center mb2">
      <div class="grow input-ico" style="min-width:200px"><i class="fas fa-magnifying-glass"></i><input class="input" id="q" placeholder="Search name, code, plan..."></div>
      <select class="select" id="flt" style="width:auto"><option value="all">All</option><option value="active">Active</option><option value="expired">Expired</option><option value="suspended">Suspended</option><option value="banned">Banned</option></select>
      <button class="btn btn-primary" onclick="openCreate()"><i class="fas fa-plus"></i> Generate code</button>
    </div>
    <div class="pgrid" id="pgrid"></div>
  </section>

  <!-- ============ USERS ============ -->
  <section id="t-users" class="mt2 hide">
    <div class="flex wrap gap2 items-center mb2">
      <div class="grow input-ico" style="min-width:200px"><i class="fas fa-magnifying-glass"></i><input class="input" id="uq" placeholder="Search name, code, plan, note..."></div>
      <select class="select" id="uflt" style="width:auto"><option value="all">All users</option><option value="active">Active</option><option value="expired">Expired</option><option value="suspended">Suspended</option><option value="banned">Banned</option></select>
      <select class="select" id="usort" style="width:auto"><option value="created">Newest</option><option value="name">Name</option><option value="expiry">Expiring soon</option><option value="login">Last login</option></select>
    </div>
    <div class="card" style="padding:0"><div class="utable-wrap"><table class="utable"><thead><tr><th>User</th><th>Status</th><th>Validity</th><th>Servers</th><th>Last login</th><th></th></tr></thead><tbody id="ubody"></tbody></table></div></div>
    <div class="tiny faint mt1" id="ucount"></div>
  </section>

  <!-- ============ ALL FILES (every running bot file, across every user) ============ -->
  <section id="t-files" class="mt2 hide">
    <div class="flex wrap gap2 items-center mb2">
      <div class="grow input-ico" style="min-width:200px"><i class="fas fa-magnifying-glass"></i><input class="input" id="fq" placeholder="Search file, server, user..."></div>
      <button class="btn" onclick="loadFiles()"><i class="fas fa-rotate"></i> Refresh</button>
    </div>
    <div class="card" style="padding:0"><div class="utable-wrap"><table class="utable"><thead><tr><th>File</th><th>Server</th><th>User</th><th>Uptime</th><th></th></tr></thead><tbody id="fbody"></tbody></table></div></div>
    <div class="tiny faint mt1" id="fcount"></div>
  </section>

  <!-- ============ BANNED ============ -->
  <section id="t-banned" class="mt2 hide">
    <div class="flex wrap gap2 items-center mb2">
      <div class="grow input-ico" style="min-width:200px"><i class="fas fa-magnifying-glass"></i><input class="input" id="bq" placeholder="Search banned users..."></div>
    </div>
    <div class="pgrid" id="bgrid"></div>
  </section>

  <!-- ============ WALLET ============ -->
  <section id="t-wallet" class="mt2 hide">
    <div class="grid cols-2">
      <div class="card wl-hero">
        <div class="tiny" style="opacity:.8;letter-spacing:.12em;font-weight:700"><i class="fas fa-vault"></i> TOTAL HELD IN USER WALLETS</div>
        <div class="wl-big" id="wlTotal">৳0.00</div>
        <div class="small" style="opacity:.85"><b id="wlCount">0</b> wallet(s) with balance</div>
      </div>
      <div class="card">
        <div class="card-title mb2"><i class="fas fa-sliders"></i> Add-money settings</div>
        <div class="three">
          <div class="field"><label>MIN AMOUNT</label><input class="input mono" type="number" step="0.01" min="0.01" id="wMin"></div>
          <div class="field"><label>MAX AMOUNT</label><input class="input mono" type="number" step="0.01" min="0.01" id="wMax"></div>
          <div class="field"><label>CURRENCY</label><input class="input mono" maxlength="3" id="wCur" placeholder="$"></div>
        </div>
        <button class="btn btn-primary" onclick="saveWalletSettings()"><i class="fas fa-floppy-disk"></i> Save settings</button>
        <p class="tiny faint mt2">Users add money through your payment gateway (Payments tab) within these limits.</p>
      </div>
    </div>
    <div class="flex wrap gap2 items-center mt2 mb2">
      <div class="grow input-ico" style="min-width:200px"><i class="fas fa-magnifying-glass"></i><input class="input" id="wq" placeholder="Search user, code..."></div>
      <select class="select" id="wsort" style="width:auto"><option value="bal">Highest balance</option><option value="name">Name</option><option value="created">Newest</option></select>
    </div>
    <div class="card" style="padding:0"><div class="utable-wrap"><table class="utable" style="min-width:560px"><thead><tr><th>User</th><th>Balance</th><th></th></tr></thead><tbody id="wbody"></tbody></table></div></div>
    <div class="tiny faint mt1" id="wcount"></div>
  </section>

  <!-- ============ REDEEM CODES ============ -->
  <section id="t-redeem" class="mt2 hide">
    <div class="grid cols-4 keep2">
      <div class="card"><div class="kpi"><div class="ico" style="color:var(--ok)"><i class="fas fa-circle-check"></i></div><div><div class="n" id="rActive">0</div><div class="l">Active codes</div></div></div></div>
      <div class="card"><div class="kpi"><div class="ico"><i class="fas fa-gift"></i></div><div><div class="n" id="rTotal">0</div><div class="l">Total codes</div></div></div></div>
      <div class="card"><div class="kpi"><div class="ico" style="color:var(--warn)"><i class="fas fa-coins"></i></div><div><div class="n" id="rRedeemed">0</div><div class="l">Value redeemed</div></div></div></div>
      <div class="card"><div class="kpi"><div class="ico" style="color:var(--sky)"><i class="fas fa-wallet"></i></div><div><div class="n" id="rHeld">0</div><div class="l">Held in wallets</div></div></div></div>
    </div>
    <div class="card mt2">
      <div class="card-title mb2"><i class="fas fa-wand-magic-sparkles"></i> Generate redeem codes</div>
      <div class="three">
        <div class="field"><label>AMOUNT PER CODE</label><input class="input mono" type="number" step="0.01" min="0.01" id="rAmt" placeholder="10"></div>
        <div class="field"><label>HOW MANY CODES</label><input class="input mono" type="number" min="1" max="100" value="1" id="rCount"></div>
        <div class="field"><label>USES PER CODE</label><input class="input mono" type="number" min="1" value="1" id="rUses"></div>
      </div>
      <div class="three">
        <div class="field"><label>EXPIRES IN (DAYS) <span class="faint">0 = never</span></label><input class="input mono" type="number" min="0" max="3650" value="0" id="rDays"></div>
        <div class="field"><label>CUSTOM CODE <span class="faint">optional</span></label><input class="input mono" id="rCustom" maxlength="20" placeholder="e.g. WELCOME50" style="text-transform:uppercase"></div>
        <div class="field"><label>NOTE <span class="faint">private</span></label><input class="input" id="rNote" maxlength="60" placeholder="e.g. Giveaway"></div>
      </div>
      <div class="flex gap2 wrap items-center"><button class="btn btn-primary" id="rBtn" onclick="createRedeem()"><i class="fas fa-bolt"></i> Generate</button><span class="tiny faint">Each code can be used once per user. Custom code creates a single code.</span></div>
    </div>
    <div class="flex wrap gap2 items-center mt2 mb2">
      <div class="grow input-ico" style="min-width:200px"><i class="fas fa-magnifying-glass"></i><input class="input" id="rq" placeholder="Search code or note..."></div>
      <select class="select" id="rflt" style="width:auto"><option value="all">All</option><option value="active">Active</option><option value="used up">Used up</option><option value="expired">Expired</option><option value="disabled">Disabled</option></select>
    </div>
    <div class="card" style="padding:0"><div class="utable-wrap"><table class="utable"><thead><tr><th>Code</th><th>Amount</th><th>Uses</th><th>Expires</th><th>Status</th><th></th></tr></thead><tbody id="rbody"></tbody></table></div></div>
    <div class="tiny faint mt1" id="rcount"></div>
  </section>

  <!-- ============ REFERRALS ============ -->
  <section id="t-referrals" class="mt2 hide">
    <div class="grid cols-3 keep2">
      <div class="card"><div class="kpi"><div class="ico"><i class="fas fa-user-group"></i></div><div><div class="n" id="fReferrals">0</div><div class="l">Total referrals</div></div></div></div>
      <div class="card"><div class="kpi"><div class="ico" style="color:var(--ok)"><i class="fas fa-user-check"></i></div><div><div class="n" id="fReferrers">0</div><div class="l">Active referrers</div></div></div></div>
      <div class="card"><div class="kpi"><div class="ico" style="color:var(--warn)"><i class="fas fa-coins"></i></div><div><div class="n" id="fPaid">0</div><div class="l">Rewards paid</div></div></div></div>
    </div>
    <div class="card mt2">
      <div class="card-title mb2"><i class="fas fa-sliders"></i> Referral settings</div>
      <div class="two">
        <div class="field"><label>REWARD PER REFERRAL</label><input class="input mono" type="number" step="0.01" min="0" id="fReward"></div>
        <div class="setting-row" style="align-self:end;border:0"><div><div class="bold small">Referral system enabled</div><div class="tiny faint">Turn off to pause all rewards</div></div><label class="switch"><input type="checkbox" id="fEnabled"><span></span></label></div>
      </div>
      <button class="btn btn-primary" onclick="saveReferral()"><i class="fas fa-floppy-disk"></i> Save settings</button>
      <p class="tiny faint mt2">A referrer is rewarded once when a friend, coming through their link (<span class="mono">/r/CODE</span>), starts a brand-new panel (free plan or paid purchase). The same connection can only be counted once per referrer.</p>
    </div>
    <div class="card mt2" style="padding:0">
      <div class="card-title" style="padding:16px 16px 0"><i class="fas fa-ranking-star"></i> Top referrers</div>
      <div class="utable-wrap"><table class="utable" style="min-width:480px"><thead><tr><th>User</th><th>Referrals</th><th>Earned</th></tr></thead><tbody id="fBody"></tbody></table></div>
    </div>
  </section>

  <!-- ============ SITE ============ -->
  <section id="t-site" class="mt2 hide">
    <div class="grid cols-2">
      <div class="card">
        <div class="card-title mb2"><i class="fas fa-pen-ruler"></i> Branding &amp; hero</div>
        <div class="field"><label>BRAND NAME</label><input class="input" id="sBrand"></div>
        <div class="field"><label>TAGLINE (navbar badge)</label><input class="input" id="sTag"></div>
        <div class="field"><label>HERO TITLE</label><input class="input" id="sHeroT"></div>
        <div class="field"><label>HERO TEXT</label><textarea class="textarea" id="sHeroS" style="font-family:inherit;min-height:100px"></textarea></div>
        <div class="field" style="margin:0"><label>ANNOUNCEMENT <span class="faint">(shown on every user dashboard — leave empty to hide)</span></label><input class="input" id="sAnn" placeholder="e.g. Maintenance tonight 2AM"></div>
      </div>
      <div class="card">
        <div class="card-title mb2"><i class="fas fa-link"></i> Links &amp; numbers</div>
        <div class="field"><label>TELEGRAM BOT / GET STARTED LINK</label><input class="input" id="lBot"></div>
        <div class="field"><label>SUPPORT / CONTACT LINK</label><input class="input" id="lSup"></div>
        <div class="two"><div class="field"><label>CHANNEL LINK</label><input class="input" id="lCh"></div><div class="field"><label>GROUP LINK</label><input class="input" id="lGr"></div></div>
        <div class="label mt1">HERO STATS</div>
        <div id="statEd"></div>
      </div>
    </div>
    <div class="card mt2">
      <div class="flex justify-between items-center wrap gap2 mb2"><div class="card-title"><i class="fas fa-tags"></i> Pricing plans</div><button class="btn btn-sm" onclick="addPlan()"><i class="fas fa-plus"></i> Add plan</button></div>
      <div class="grid cols-3" id="planEd" style="align-items:start"></div>
    </div>
    <div class="flex gap2 mt3 wrap"><button class="btn btn-primary" onclick="saveSite()"><i class="fas fa-floppy-disk"></i> Save changes</button><a href="/" target="_blank" class="btn"><i class="fas fa-eye"></i> Preview landing</a></div>
  </section>

  <!-- ============ PAYMENTS ============ -->
  <section id="t-payments" class="mt2 hide">
    <div class="card mb2">
      <div class="card-title mb2"><i class="fas fa-gear"></i> Payment gateway</div>
      <p class="small muted mb2">Fill in your gateway details. Plans with an amount &gt; 0 get a real "Buy Now" (payment link → verify → auto-activate). Plans with amount <b>0</b> (e.g. Free) activate instantly with no payment. If you only enter <b>API URL</b> (e.g. <span class="mono">https://pay.emonpay.xyz/api</span>), Gateway URL and Verify URL are filled automatically (<span class="mono">/checkout-v2</span> and <span class="mono">/verify-payment</span>).</p>
      <div class="two">
        <div class="field"><label>BRAND KEY (API KEY)</label><input class="input mono" id="gBrand" placeholder="your brand / API key" autocomplete="off"></div>
        <div class="field"><label>API URL <span class="faint">(base)</span></label><input class="input mono" id="gApi" placeholder="https://pay.emonpay.xyz/api" autocomplete="off"></div>
        <div class="field"><label>GATEWAY URL <span class="faint">(create payment)</span></label><input class="input mono" id="gUrl" placeholder="https://pay.emonpay.xyz/api/checkout-v2" autocomplete="off"></div>
        <div class="field"><label>VERIFY URL</label><input class="input mono" id="gVerify" placeholder="https://pay.emonpay.xyz/api/verify-payment" autocomplete="off"></div>
      </div>
      <button class="btn btn-primary" onclick="saveGateway()"><i class="fas fa-floppy-disk"></i> Save gateway</button>
      <p class="tiny faint mt2">Set the <b>price amount</b> per plan (in your gateway's currency) and <b>duration / limits</b> in the Site &amp; Landing tab's plan editor — those drive what gets auto-applied after a successful payment.</p>
    </div>
    <div class="card" style="padding:0">
      <div class="flex justify-between items-center gap2" style="padding:16px 16px 0">
        <div class="card-title"><i class="fas fa-receipt"></i> Recent payments</div>
        <button class="btn btn-sm" onclick="loadPayments()"><i class="fas fa-rotate"></i> Refresh</button>
      </div>
      <div class="utable-wrap"><table class="utable"><thead><tr><th>Plan</th><th>Amount</th><th>Status</th><th>Code / panel</th><th>Created</th><th></th></tr></thead><tbody id="payBody"></tbody></table></div>
    </div>
  </section>

  <!-- ============ MANUAL PAY ============ -->
  <section id="t-manual" class="mt2 hide">
    <div class="card" style="padding:0">
      <div class="flex justify-between items-center gap2 wrap" style="padding:16px 16px 0">
        <div class="card-title"><i class="fas fa-inbox"></i> Payment requests</div>
        <div class="flex gap1"><select class="select" id="mFlt" style="width:auto" onchange="renderManualAdmin()"><option value="pending">Pending</option><option value="all">All</option><option value="approved">Approved</option><option value="rejected">Rejected</option></select><button class="btn btn-sm" onclick="loadManualAdmin()"><i class="fas fa-rotate"></i></button></div>
      </div>
      <div class="utable-wrap"><table class="utable" style="min-width:720px"><thead><tr><th>User</th><th>For</th><th>Amount</th><th>Method / TrxID</th><th>Status</th><th></th></tr></thead><tbody id="mBody"></tbody></table></div>
    </div>
    <div class="card mt2">
      <div class="card-title mb2"><i class="fas fa-gear"></i> Payment methods</div>
      <p class="small muted mb2">Users only see methods that have a <b>number</b>. Leave the number empty to hide a method.</p>
      <div id="mMeths" class="flex col gap2"></div>
      <div class="flex gap1 wrap mt2"><button class="btn btn-sm" onclick="addMethod()"><i class="fas fa-plus"></i> Add method</button></div>
      <div class="field mt2"><label>INSTRUCTIONS SHOWN TO USERS</label><textarea class="textarea" id="mInstr" maxlength="400" style="min-height:70px;font-family:inherit"></textarea></div>
      <div class="setting-row"><div><div class="bold small">Enable manual payments</div><div class="tiny faint">Turn off to hide this option everywhere</div></div><label class="switch"><input type="checkbox" id="mOn"><span></span></label></div>
      <button class="btn btn-primary mt2" onclick="saveManualSettings()"><i class="fas fa-floppy-disk"></i> Save methods</button>
    </div>
  </section>

  <!-- ============ SECURITY ============ -->
  <section id="t-security" class="mt2 hide">
    <div class="grid cols-2">
      <div class="card">
        <div class="card-title mb2"><i class="fas fa-key"></i> Change admin PIN</div>
        <div class="field"><label>CURRENT PIN</label><input class="input mono" type="password" id="pCur" inputmode="numeric" maxlength="8" autocomplete="off"></div>
        <div class="two"><div class="field"><label>NEW PIN (4–8 digits)</label><input class="input mono" type="password" id="pNew" inputmode="numeric" maxlength="8" autocomplete="off"></div>
        <div class="field"><label>CONFIRM NEW PIN</label><input class="input mono" type="password" id="pNew2" inputmode="numeric" maxlength="8" autocomplete="off"></div></div>
        <button class="btn btn-primary" onclick="changePin()"><i class="fas fa-check"></i> Update PIN</button>
        <p class="tiny faint mt2">After 5 wrong PIN attempts an IP is locked for 10 minutes.</p>
      </div>
      <div class="card">
        <div class="card-title mb2"><i class="fas fa-robot"></i> Bot API (auto-create codes)</div>
        <p class="small muted mb2">Lets your Telegram bot create registration codes automatically. Disabled until you generate a key.</p>
        <div class="codebox mb2"><code id="apiKey" style="font-size:.78rem;letter-spacing:.03em">—</code><button class="btn btn-xs" onclick="FX.copy(API_KEY||'')"><i class="fas fa-copy"></i></button></div>
        <div class="flex gap1 wrap"><button class="btn btn-sm btn-primary" onclick="genKey()"><i class="fas fa-rotate"></i> Generate / rotate key</button><button class="btn btn-sm btn-danger" onclick="offKey()"><i class="fas fa-ban"></i> Disable</button></div>
        <div class="label mt3">EXAMPLE</div>
        <div class="console mini" style="height:auto;padding:12px 14px;word-break:break-all" id="apiEx">—</div>
        <p class="tiny faint mt1">Params: <span class="mono">key</span>, <span class="mono">days</span>, <span class="mono">files</span>, <span class="mono">ram</span> (e.g. 1GB), <span class="mono">disk</span>, <span class="mono">cpu</span>, <span class="mono">name</span>, <span class="mono">plan</span>. Returns JSON with <span class="mono">code</span>.</p>
      </div>
    </div>
    <div class="card mt2">
      <div class="card-title mb2"><i class="fab fa-google"></i> Google sign-in</div>
      <p class="small muted mb2">Lets visitors sign up / sign in with Google on the landing page (then add money, redeem codes and buy plans). Paste your OAuth <b>Client ID</b> from Google Cloud Console → Credentials → OAuth client ID (type: Web application). Under <i>Authorized JavaScript origins</i> add your site address <span class="mono" id="gOrigin"></span>. Leave empty to disable.</p>
      <div class="field"><label>GOOGLE CLIENT ID</label><input class="input mono" id="gClient" placeholder="1234567890-abc.apps.googleusercontent.com" autocomplete="off"></div>
      <div class="flex gap2 wrap items-center"><button class="btn btn-primary" onclick="saveGoogle()"><i class="fas fa-floppy-disk"></i> Save</button><span class="tiny faint" id="gInfo"></span></div>
    </div>
  </section>
</main>

<style>
.utable-wrap{overflow-x:auto}
.utable{width:100%;border-collapse:collapse;font-size:.82rem;min-width:720px}
.utable th{text-align:left;padding:.8rem .9rem;font-size:.66rem;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);border-bottom:1px solid var(--line)}
.utable td{padding:.75rem .9rem;border-bottom:1px solid var(--line);vertical-align:middle}
.utable tr:last-child td{border-bottom:0}
.utable tbody tr:hover{background:rgba(139,92,246,.05)}
.utable tr.dim td{opacity:.75}
.ux{display:flex;gap:6px;justify-content:flex-end;flex-wrap:nowrap}
.qd{display:flex;gap:6px;flex-wrap:wrap}
.wl-hero{position:relative;overflow:hidden;color:#fff;background:linear-gradient(135deg,#0c4a6e 0%,#0e7490 55%,#115e59 100%);border:1px solid rgba(167,139,250,.25)}
.wl-hero::before{content:"";position:absolute;right:-60px;top:-80px;width:240px;height:240px;border-radius:50%;background:radial-gradient(circle,rgba(167,139,250,.35),transparent 70%)}
.wl-hero>*{position:relative}
.wl-big{font-size:2.4rem;font-weight:800;letter-spacing:-.02em;margin:6px 0 4px;font-variant-numeric:tabular-nums}
.rcode{display:inline-flex;align-items:center;gap:8px;font-family:var(--mono);font-weight:700;letter-spacing:.08em;color:#f3e8ff;cursor:pointer}
.rcode:hover{color:#fff}
.amt{font-weight:800;font-variant-numeric:tabular-nums}
.amt.pos{color:var(--ok)}.amt.neg{color:var(--bad)}
.hrow{display:flex;justify-content:space-between;gap:12px;padding:10px 0;border-bottom:1px solid var(--line);font-size:.82rem}
.hrow:last-child{border-bottom:0}
.gen-list{max-height:260px;overflow:auto;padding:12px;border-radius:14px;background:rgba(8,11,18,.6);border:1px dashed var(--line-2);font-family:var(--mono);font-weight:700;letter-spacing:.08em;color:#f3e8ff;line-height:1.9}
</style>
<script>
const $ = id => document.getElementById(id);
let PANELS = [], HOST = location.origin, API_KEY = '', SITE = null, tab = 'dashboard';

/* ---------- tabs / routing (URL hash: /flexx#users) ---------- */
const TABS = ['dashboard','codes','users','files','banned','wallet','redeem','referrals','site','manual','payments','security'];
const TITLES = {
  dashboard: ['Dashboard', 'Overview of your panel', 'fa-gauge-high'],
  codes:     ['Codes', 'Generate and manage registration codes', 'fa-ticket'],
  users:     ['Users', 'Users management', 'fa-users'],
  files:     ['All Files', 'Every file currently running, across every user', 'fa-folder-tree'],
  banned:    ['Banned', 'Banned users', 'fa-user-slash'],
  wallet:    ['Wallet', 'User balances and add-money settings', 'fa-wallet'],
  redeem:    ['Redeem Codes', 'Create and manage wallet redeem codes', 'fa-gift'],
  referrals: ['Referrals', 'Referral rewards and top referrers', 'fa-user-plus'],
  site:      ['Site & Landing', 'Branding, links and pricing plans', 'fa-palette'],
  manual:    ['Manual Pay', 'Approve bKash / Nagad / Rocket payments', 'fa-hand-holding-dollar'],
  payments:  ['Payments', 'Gateway settings and recent payments', 'fa-credit-card'],
  security:  ['Security & API', 'Admin PIN and bot API', 'fa-lock']
};
function showTab(t){
  if (!TABS.includes(t)) t = 'dashboard';
  tab = t;
  TABS.forEach(x => $('t-' + x).classList.toggle('hide', x !== t));
  document.querySelectorAll('#tabs button').forEach(b => b.classList.toggle('on', b.dataset.t === t));
  const m = TITLES[t];
  $('pageTitle').textContent = m[0]; $('pageSub').textContent = m[1]; $('pageIcon').className = 'fas ' + m[2];
  document.title = m[0] + ' | Admin | ' + {{ site.brand|tojson }};
  if (t === 'files') loadFiles();
  if (t === 'site' && !SITE) loadSite();
  if (t === 'payments') loadPayments();
  if (t === 'manual') loadManualAdmin();
  if (t === 'security') loadGoogle();
  if (t === 'wallet' || t === 'redeem') loadRedeem();
  if (t === 'referrals') { loadRedeem(); loadReferrals(); }
  if (t === 'wallet') renderWallet();
  window.scrollTo(0, 0);
}
function navTo(t){
  if (!TABS.includes(t)) t = 'dashboard';
  if (location.hash !== '#' + t) location.hash = t;   // triggers hashchange -> showTab
  else showTab(t);
}
document.querySelectorAll('#tabs button').forEach(b => b.onclick = () => { navTo(b.dataset.t); FX.menu('adminMenu', false); });
window.addEventListener('hashchange', () => showTab(location.hash.slice(1)));

/* ---------- overview ---------- */
function sysBar(id, v){ $('s' + id).textContent = Math.round(v) + '%'; const b = $('bs' + id); b.style.width = v + '%'; b.parentElement.className = 'bar' + (v > 90 ? ' bad' : v > 75 ? ' warn' : ''); }
async function load(){
  const j = await FX.api('/flexx/api/overview', {loginUrl:'/flexx'}); if (j.status !== 'success') return;
  PANELS = j.panels; HOST = j.host; API_KEY = j.api_key;
  $('kPanels').textContent = j.kpi.panels; $('kActive').textContent = j.kpi.active; $('kRun').textContent = j.kpi.running_files;
  $('kExp').textContent = j.kpi.expired + j.kpi.suspended + (j.kpi.banned || 0);
  const bc = $('bCnt'); bc.textContent = j.kpi.banned || 0; bc.style.display = j.kpi.banned ? '' : 'none';
  sysBar('Cpu', j.system.cpu); sysBar('Ram', j.system.ram); sysBar('Disk', j.system.disk);
  $('apiKey').textContent = API_KEY || 'Disabled';
  $('apiEx').textContent = API_KEY ? HOST + '/api/create?key=' + API_KEY + '&days=7&files=3&ram=1GB&disk=1GB&cpu=50&name=Rahim' : 'Generate a key to see the URL.';
  const rv = j.revenue || {}, cu = WSET.currency || '৳';
  $('rvToday').textContent = cu + (rv.today || 0).toFixed(0); $('rvWeek').textContent = cu + (rv.week || 0).toFixed(0); $('rvTotal').textContent = cu + (rv.total || 0).toFixed(0);
  $('rvPend').textContent = rv.pending || 0; $('rvAcc').textContent = rv.accounts || 0; $('rvHeld').textContent = cu + (rv.wallets || 0).toFixed(2);
  const mx = Math.max(1, ...(rv.daily || [0]));
  $('rvChart').innerHTML = (rv.daily || []).map((v, i) => '<div class="b" title="' + cu + v + '"><em>' + (v ? cu + Math.round(v) : '') + '</em><i style="height:' + Math.max(3, v / mx * 120) + 'px"></i><span>' + FX.esc(rv.labels[i]) + '</span></div>').join('');
  const mc = $('mCnt'); mc.textContent = rv.pending || 0; mc.style.display = rv.pending ? '' : 'none';
  render(); renderUsers(); renderBanned(); renderWallet();
  if (tab === 'wallet' || tab === 'redeem') loadRedeem();
}
function pct(a, b){ return b ? Math.min(100, a / b * 100) : 0; }
function barCls(p){ return p > 90 ? 'bad' : p > 70 ? 'warn' : ''; }
function stateBadge(p){ return p.state === 'active' ? '<span class="badge b-ok' + (p.running ? ' live' : '') + '">Active</span>' : p.state === 'expired' ? '<span class="badge b-bad">Expired</span>' : p.state === 'banned' ? '<span class="badge b-bad">Banned</span>' : '<span class="badge b-warn">Suspended</span>'; }
function render(){
  const q = $('q').value.trim().toLowerCase(), f = $('flt').value;
  const list = PANELS.filter(p => (f === 'all' || p.state === f) && (!q || (p.name + ' ' + p.code + ' ' + p.plan + ' ' + (p.note || '')).toLowerCase().includes(q)));
  if (!list.length) { $('pgrid').innerHTML = '<div class="card empty" style="grid-column:1/-1"><i class="fas fa-ticket"></i>' + (PANELS.length ? 'No codes match your filter.' : 'No registration codes yet. Click <b>Generate code</b> to create the first one.') + '</div>'; return; }
  $('pgrid').innerHTML = list.map(p => {
    const rp = pct(p.running, p.max_files), mp = pct(p.ram_used_mb, p.ram_mb), dp = pct(p.disk_used_mb, p.disk_mb);
    const exp = p.expiry === null ? '<i class="fas fa-infinity"></i> Lifetime' : (p.state === 'expired' ? 'Expired ' + p.expiry.slice(0, 10) : p.days_left + ' day' + (p.days_left === 1 ? '' : 's') + ' left');
    return '<div class="card pc ' + (p.state !== 'active' ? 'dim' : '') + '" data-id="' + p.id + '">' +
      '<div class="flex justify-between items-center gap2"><div style="min-width:0"><div class="bold ellipsis" style="font-size:1rem">' + FX.esc(p.name || 'Unnamed') + '</div><div class="tiny muted">' + FX.esc(p.plan) + (p.note ? ' · ' + FX.esc(p.note) : '') + '</div></div>' + stateBadge(p) + '</div>' +
      '<div class="codebox"><code>' + FX.esc(p.code) + '</code><button class="btn btn-xs" data-a="copy" title="Copy code"><i class="fas fa-copy"></i></button><button class="btn btn-xs" data-a="link" title="Copy login link"><i class="fas fa-link"></i></button></div>' +
      '<div class="mini">' +
        '<div><div class="k">Servers</div><div class="v">' + p.running + ' / ' + p.max_files + '</div><div class="bar ' + barCls(rp) + '"><i style="width:' + rp + '%"></i></div></div>' +
        '<div><div class="k">RAM</div><div class="v">' + FX.mb(p.ram_used_mb) + ' / ' + FX.mb(p.ram_mb) + '</div><div class="bar ' + barCls(mp) + '"><i style="width:' + mp + '%"></i></div></div>' +
        '<div><div class="k">Disk</div><div class="v">' + FX.mb(p.disk_used_mb) + ' / ' + FX.mb(p.disk_mb) + '</div><div class="bar ' + barCls(dp) + '"><i style="width:' + dp + '%"></i></div></div>' +
      '</div>' +
      '<div class="flex justify-between wrap gap1 tiny muted"><span><i class="fas fa-hourglass-half"></i> ' + exp + '</span><span><i class="fas fa-microchip"></i> CPU ' + (p.cpu_limit ? p.cpu_limit + '%' : '∞') + '</span><span><i class="fas fa-clock-rotate-left"></i> ' + (p.last_login ? p.last_login.replace('T', ' ').slice(0, 16) : 'never logged in') + '</span></div>' +
      '<div class="pa"><button class="btn btn-sm" data-a="edit"><i class="fas fa-sliders"></i> Edit</button><button class="btn btn-sm" data-a="days"><i class="fas fa-calendar-plus"></i> +Days</button>' +
      (p.suspended ? '<button class="btn btn-sm btn-ok" data-a="resume"><i class="fas fa-play"></i> Resume</button>' : '<button class="btn btn-sm btn-warn" data-a="suspend"><i class="fas fa-pause"></i> Suspend</button>') +
      (p.banned ? '<button class="btn btn-sm btn-ok" data-a="unban"><i class="fas fa-user-check"></i> Unban</button>' : '<button class="btn btn-sm btn-danger" data-a="ban"><i class="fas fa-user-slash"></i> Ban</button>') +
      (p.running ? '<button class="btn btn-sm" data-a="stopall"><i class="fas fa-stop"></i> Stop</button>' : '') +
      '<button class="btn btn-sm ic" data-a="regen" title="New code"><i class="fas fa-rotate"></i></button><button class="btn btn-sm btn-danger ic" data-a="del" title="Delete"><i class="fas fa-trash"></i></button></div>' +
      '</div>';
  }).join('');
}
$('q').oninput = render; $('flt').onchange = render;
$('pgrid').addEventListener('click', async e => {
  const b = e.target.closest('button[data-a]'); if (!b) return;
  const id = b.closest('.pc').dataset.id, p = PANELS.find(x => x.id === id), a = b.dataset.a;
  if (a === 'copy') return FX.copy(p.code, 'Code copied!');
  if (a === 'link') return FX.copy(HOST + '/login?code=' + p.code, 'Login link copied!');
  if (a === 'edit') return openEdit(p);
  if (a === 'days') return openExtend(p);
  if (a === 'ban') return openBan(p);
  if (a === 'unban') return doUnban(p);
  if (a === 'suspend') return put(id, {suspended:true}, 'Suspended — files stopped');
  if (a === 'resume') return put(id, {suspended:false}, 'Resumed');
  if (a === 'stopall') { await FX.api('/flexx/api/panels/' + id + '/stop_all', {body:{}}); FX.toast('Stopped all files', 'warning'); return load(); }
  if (a === 'regen') {
    if (!await FX.confirm({title:'Generate a new code?', text:'The old code stops working immediately. The user must log in again with the new code.', ok:'Generate', danger:true})) return;
    const j = await FX.api('/flexx/api/panels/' + id + '/regen', {body:{}}); if (j.status === 'success') { FX.toast('New code: ' + j.panel.code, 'success', 6000); load(); } return;
  }
  if (a === 'del') {
    if (!await FX.confirm({title:'Delete "' + FX.esc(p.name || p.code) + '"?', text:'All files and running scripts of this panel will be permanently removed.', ok:'Delete forever', danger:true})) return;
    await FX.api('/flexx/api/panels/' + id, {method:'DELETE', body:{}}); FX.toast('Deleted', 'success', 1800); load();
  }
});
async function put(id, body, msg){
  const j = await FX.api('/flexx/api/panels/' + id, {method:'PUT', body});
  FX.toast(j.status === 'success' ? msg : j.msg, j.status === 'success' ? 'success' : 'error'); load();
}


/* ---------- users list / banned list / quick actions ---------- */
function expTxt(p){ return p.expiry === null ? '<i class="fas fa-infinity"></i> Lifetime' : (p.state === 'expired' ? 'Expired ' + p.expiry.slice(0, 10) : p.days_left + ' day' + (p.days_left === 1 ? '' : 's') + ' left<div class="tiny faint">' + p.expiry.slice(0, 10) + '</div>'); }
function matches(p, q){ return !q || (p.name + ' ' + p.code + ' ' + p.plan + ' ' + (p.note || '') + ' ' + (p.ban_reason || '')).toLowerCase().includes(q); }
function renderUsers(){
  const q = $('uq').value.trim().toLowerCase(), f = $('uflt').value, so = $('usort').value;
  const list = PANELS.filter(p => (f === 'all' || p.state === f) && matches(p, q));
  const key = {created:(a, b) => b.created.localeCompare(a.created), name:(a, b) => (a.name || '~').localeCompare(b.name || '~'),
    expiry:(a, b) => (a.expiry || '9999').localeCompare(b.expiry || '9999'), login:(a, b) => (b.last_login || '').localeCompare(a.last_login || '')}[so];
  list.sort(key);
  $('ucount').textContent = list.length + ' of ' + PANELS.length + ' users';
  $('ubody').innerHTML = list.length ? list.map(p =>
    '<tr class="' + (p.state !== 'active' ? 'dim' : '') + '" data-id="' + p.id + '">' +
    '<td><div class="bold">' + FX.esc(p.name || 'Unnamed') + '</div>' + (p.email ? '<div class="tiny" style="color:var(--ice)"><i class="fas fa-envelope"></i> ' + FX.esc(p.email) + '</div>' : '') + '<div class="tiny muted mono">' + FX.esc(p.code) + ' · ' + FX.esc(p.plan) + '</div>' + (p.note && !p.email ? '<div class="tiny faint">' + FX.esc(p.note) + '</div>' : '') + '</td>' +
    '<td>' + stateBadge(p) + (p.banned && p.ban_reason ? '<div class="tiny faint" style="margin-top:4px;max-width:160px">' + FX.esc(p.ban_reason) + '</div>' : '') + '</td>' +
    '<td>' + expTxt(p) + '</td>' +
    '<td>' + p.running + ' running / ' + p.servers + ' <span class="faint">(max ' + p.max_files + ')</span></td>' +
    '<td>' + (p.last_login ? p.last_login.replace('T', ' ').slice(0, 16) : '<span class="faint">never</span>') + '<div class="tiny faint">' + (p.logins || 0) + ' logins</div></td>' +
    '<td><div class="ux"><button class="btn btn-sm" data-u="pw" title="Set login password"><i class="fas fa-key"></i></button><button class="btn btn-sm" data-u="extend" title="Extend validity"><i class="fas fa-calendar-plus"></i></button><button class="btn btn-sm" data-u="edit" title="Edit"><i class="fas fa-sliders"></i></button>' +
    (p.banned ? '<button class="btn btn-sm btn-ok" data-u="unban"><i class="fas fa-user-check"></i> Unban</button>' : '<button class="btn btn-sm btn-danger" data-u="ban"><i class="fas fa-user-slash"></i> Ban</button>') + '</div></td></tr>'
  ).join('') : '<tr><td colspan="6"><div class="empty" style="padding:30px"><i class="fas fa-users"></i>No users match.</div></td></tr>';
}
function renderBanned(){
  const q = $('bq').value.trim().toLowerCase();
  const list = PANELS.filter(p => p.banned && matches(p, q));
  $('bgrid').innerHTML = list.length ? list.map(p =>
    '<div class="card pc dim" data-id="' + p.id + '">' +
    '<div class="flex justify-between items-center gap2"><div style="min-width:0"><div class="bold ellipsis" style="font-size:1rem">' + FX.esc(p.name || 'Unnamed') + '</div><div class="tiny muted">' + FX.esc(p.plan) + (p.note ? ' · ' + FX.esc(p.note) : '') + '</div></div>' + stateBadge(p) + '</div>' +
    '<div class="codebox"><code>' + FX.esc(p.code) + '</code></div>' +
    '<div class="small"><span class="faint">Reason:</span> ' + (p.ban_reason ? FX.esc(p.ban_reason) : '<span class="faint">not given</span>') + '</div>' +
    '<div class="tiny muted">Banned ' + (p.banned_at ? p.banned_at.replace('T', ' ').slice(0, 16) : '-') + ' · ' + (p.expiry === null ? 'Lifetime' : (p.state === 'expired' ? 'Expired ' : '') + (p.days_left + ' days left')) + '</div>' +
    '<div class="pa"><button class="btn btn-sm btn-ok" data-b="unban"><i class="fas fa-user-check"></i> Unban</button><button class="btn btn-sm" data-b="reason"><i class="fas fa-pen"></i> Reason</button><button class="btn btn-sm" data-b="extend"><i class="fas fa-calendar-plus"></i> Extend</button><button class="btn btn-sm" data-b="edit"><i class="fas fa-sliders"></i> Edit</button><button class="btn btn-sm btn-danger ic" data-b="del" title="Delete"><i class="fas fa-trash"></i></button></div></div>'
  ).join('') : '<div class="card empty" style="grid-column:1/-1"><i class="fas fa-user-check"></i>No banned users.</div>';
}
$('uq').oninput = renderUsers; $('uflt').onchange = renderUsers; $('usort').onchange = renderUsers; $('bq').oninput = renderBanned;

/* ---------- all files (every running bot file, across every user) ---------- */
let RFILES = [];
async function loadFiles(){
  const j = await FX.api('/flexx/api/running_files', {loginUrl:'/flexx'}); if (j.status !== 'success') return;
  RFILES = j.files; renderFiles();
}
function fmtUptime(s){
  s = s || 0; const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return h > 0 ? h + 'h ' + m + 'm' : m + 'm';
}
function renderFiles(){
  const q = ($('fq').value || '').trim().toLowerCase();
  const list = RFILES.filter(f => !q || (f.main_file + ' ' + f.server_name + ' ' + f.panel_name + ' ' + f.panel_code).toLowerCase().includes(q));
  $('fcount').textContent = list.length + ' of ' + RFILES.length + ' running file(s)';
  $('fbody').innerHTML = list.length ? list.map(f =>
    '<tr data-p="' + f.panel_id + '" data-s="' + f.server_id + '" data-m="' + FX.esc(f.main_file) + '">' +
    '<td><div class="bold mono">' + FX.esc(f.main_file || '-') + '</div><div class="tiny faint">' + FX.esc(f.language) + '</div></td>' +
    '<td>' + FX.esc(f.server_name) + '</td>' +
    '<td><div class="bold">' + FX.esc(f.panel_name) + '</div><div class="tiny muted mono">' + FX.esc(f.panel_code) + '</div></td>' +
    '<td>' + fmtUptime(f.uptime) + '</td>' +
    '<td><button class="btn btn-sm" data-dl><i class="fas fa-download" style="color:#e879f9"></i> Download</button></td></tr>'
  ).join('') : '<tr><td colspan="5"><div class="empty" style="padding:30px"><i class="fas fa-folder-open"></i>No files are currently running.</div></td></tr>';
}
$('fq').oninput = renderFiles;
$('fbody').addEventListener('click', e => {
  const b = e.target.closest('[data-dl]'); if (!b) return;
  const tr = b.closest('tr');
  const url = '/flexx/api/download_file?panel=' + encodeURIComponent(tr.dataset.p) + '&server=' + encodeURIComponent(tr.dataset.s) + '&filename=' + encodeURIComponent(tr.dataset.m);
  location.href = url;
});
async function rowAction(id, a){
  const p = PANELS.find(x => x.id === id); if (!p) return;
  if (a === 'edit') return openEdit(p);
  if (a === 'pw') return openPw(p);
  if (a === 'extend') return openExtend(p);
  if (a === 'ban') return openBan(p);
  if (a === 'reason') return openBan(p, true);
  if (a === 'unban') return doUnban(p);
  if (a === 'del') {
    if (!await FX.confirm({title:'Delete "' + FX.esc(p.name || p.code) + '"?', text:'All files and running scripts of this user will be permanently removed.', ok:'Delete forever', danger:true})) return;
    await FX.api('/flexx/api/panels/' + id, {method:'DELETE', body:{}}); FX.toast('Deleted', 'success', 1800); load();
  }
}
$('ubody').addEventListener('click', e => { const b = e.target.closest('button[data-u]'); if (b) rowAction(b.closest('tr').dataset.id, b.dataset.u); });
$('bgrid').addEventListener('click', e => { const b = e.target.closest('button[data-b]'); if (b) rowAction(b.closest('.pc').dataset.id, b.dataset.b); });

function openBan(p, editOnly){
  const m = FX.modal({title:'<i class="fas fa-user-slash" style="color:#fb7185"></i> &nbsp;' + (editOnly ? 'Ban reason' : 'Ban user') + ' · ' + FX.esc(p.name || p.code),
    body:(editOnly ? '' : '<p class="small muted mb2">The user is logged out immediately, all their servers are stopped, and they cannot log in until you unban them. Their files are kept.</p>') +
      '<div class="field" style="margin:0"><label>REASON <span class="faint">(optional, shown to the user at login)</span></label><input class="input" id="banWhy" value="' + FX.esc(p.ban_reason || '') + '" placeholder="e.g. Abuse / spam / payment issue"></div>',
    foot:'<button class="btn" data-c>Cancel</button><button class="btn btn-danger" data-s><i class="fas fa-user-slash"></i> ' + (editOnly ? 'Save' : 'Ban user') + '</button>'});
  m.q('[data-c]').onclick = m.close;
  m.q('[data-s]').onclick = async () => { const why = m.q('#banWhy').value; m.close(); await put(p.id, {banned:true, ban_reason:why}, editOnly ? 'Reason updated' : 'User banned - files stopped'); };
}
async function doUnban(p){
  if (!await FX.confirm({title:'Unban "' + FX.esc(p.name || p.code) + '"?', text:'The user can log in again with their code.', ok:'Unban'})) return;
  put(p.id, {banned:false}, 'User unbanned');
}
function openExtend(p){
  const cur = p.expiry === null ? 'Lifetime (never expires)' : (p.state === 'expired' ? 'Expired on ' + p.expiry.slice(0, 10) : p.days_left + ' days left (until ' + p.expiry.slice(0, 10) + ')');
  const m = FX.modal({title:'<i class="fas fa-calendar-plus" style="color:#8b5cf6"></i> &nbsp;Extend validity · ' + FX.esc(p.name || p.code),
    body:'<p class="small muted mb2">Now: <b>' + cur + '</b></p>' +
      '<div class="label">QUICK ADD</div><div class="qd mb2">' + [1, 7, 15, 30, 90, 180, 365].map(d => '<button class="btn btn-sm" data-add="' + d + '">+' + d + 'd</button>').join('') + '<button class="btn btn-sm btn-warn" data-add="-7">-7d</button><button class="btn btn-sm" data-life="1"><i class="fas fa-infinity"></i> Lifetime</button></div>' +
      '<div class="two"><div class="field"><label>ADD DAYS <span class="faint">(negative to subtract)</span></label><input class="input" type="number" id="exAdd" placeholder="e.g. 30"></div>' +
      '<div class="field"><label>OR SET EXACT DATE</label><input class="input" type="date" id="exDate" value="' + (p.expiry ? p.expiry.slice(0, 10) : '') + '"></div></div>',
    foot:'<button class="btn" data-c>Cancel</button><button class="btn btn-primary" data-s><i class="fas fa-check"></i> Apply</button>'});
  m.q('[data-c]').onclick = m.close;
  m.el.addEventListener('click', async e => {
    const a = e.target.closest('[data-add]'), l = e.target.closest('[data-life]');
    if (a) { m.close(); await put(p.id, {add_days:+a.dataset.add}, 'Validity updated'); }
    else if (l) { m.close(); await put(p.id, {lifetime:true}, 'Set to lifetime'); }
  });
  m.q('[data-s]').onclick = async () => {
    const add = parseInt(m.q('#exAdd').value), dt = m.q('#exDate').value;
    if (add) { m.close(); return put(p.id, {add_days:add}, 'Validity updated'); }
    if (dt && (!p.expiry || dt !== p.expiry.slice(0, 10))) { m.close(); return put(p.id, {expiry_date:dt}, 'Expiry date set'); }
    FX.toast('Enter days to add or pick a date', 'warning');
  };
}

/* ---------- create / edit form ---------- */
const PRESETS = {
  Free:     {plan:'Free', max_files:1, ram_mb:1024, disk_mb:1024, cpu_limit:30, days:3},
  Standard: {plan:'Standard', max_files:3, ram_mb:1024, disk_mb:1024, cpu_limit:50, days:7},
  Premium:  {plan:'Premium', max_files:10, ram_mb:2048, disk_mb:2048, cpu_limit:80, days:30},
};
function formHtml(p, creating){
  p = p || {name:'', plan:'Standard', note:'', max_files:3, ram_mb:1024, disk_mb:1024, cpu_limit:50, days:7};
  const lifetime = !creating && p.expiry === null;
  return (creating ? '<div class="label">QUICK PRESET</div><div class="flex gap1 wrap mb2" id="presets">' + Object.keys(PRESETS).map(k => '<span class="pill ' + (k === 'Standard' ? 'on' : '') + '" data-p="' + k + '">' + k + '</span>').join('') + '<span class="pill" data-p="">Custom</span></div>' : '') +
  '<div class="two"><div class="field"><label>CUSTOMER / LABEL</label><input class="input" id="fName" value="' + FX.esc(p.name) + '" placeholder="e.g. Rahim"></div>' +
  '<div class="field"><label>PLAN NAME</label><input class="input" id="fPlan" value="' + FX.esc(p.plan) + '"></div></div>' +
  '<div class="field"><label>NOTE <span class="faint">(private, only you see it)</span></label><input class="input" id="fNote" value="' + FX.esc(p.note || '') + '" placeholder="optional"></div>' +
  '<div class="three"><div class="field"><label>SERVERS ALLOWED</label><input class="input" type="number" id="fFiles" min="1" max="100" value="' + p.max_files + '"></div>' +
  '<div class="field"><label>RAM (MB)</label><input class="input" type="number" id="fRam" min="32" step="128" value="' + p.ram_mb + '"></div>' +
  '<div class="field"><label>DISK (MB)</label><input class="input" type="number" id="fDisk" min="10" step="128" value="' + p.disk_mb + '"></div></div>' +
  '<div class="field"><label>CPU LIMIT PER FILE: <b id="cpuTxt" style="color:var(--sky)"></b></label><input type="range" id="fCpu" min="10" max="100" step="5" value="' + (p.cpu_limit || 100) + '">' +
  '<div class="setting-row" style="border:0;padding:8px 0 0"><span class="small muted">No CPU limit</span><label class="switch"><input type="checkbox" id="fCpuOff" ' + (p.cpu_limit === 0 ? 'checked' : '') + '><span></span></label></div></div>' +
  (creating
    ? '<div class="two"><div class="field"><label>VALIDITY (DAYS)</label><input class="input" type="number" id="fDays" min="1" max="3650" value="' + p.days + '"></div><div class="field"><label>HOW MANY CODES</label><input class="input" type="number" id="fCount" min="1" max="50" value="1"></div></div>'
    : '<div class="two"><div class="field"><label>SET VALIDITY FROM TODAY (DAYS)</label><input class="input" type="number" id="fDays" min="1" max="3650" placeholder="' + (p.expiry ? 'now: ' + p.days_left + ' days left' : 'lifetime') + '"></div><div class="field"><label>OR ADD DAYS</label><input class="input" type="number" id="fAdd" placeholder="0"></div></div>') +
  (creating ? '' : '<div class="field"><label>OR SET EXACT EXPIRY DATE</label><input class="input" type="date" id="fDate" value="' + (p.expiry ? p.expiry.slice(0, 10) : '') + '"></div>') +
  '<div class="setting-row"><div><div class="bold small">Lifetime (never expires)</div></div><label class="switch"><input type="checkbox" id="fLife" ' + (lifetime ? 'checked' : '') + '><span></span></label></div>' +
  (creating ? '' : '<div class="setting-row"><div><div class="bold small">Suspended</div><div class="tiny faint">Blocks login and stops all files</div></div><label class="switch"><input type="checkbox" id="fSusp" ' + (p.suspended ? 'checked' : '') + '><span></span></label></div>' +
    '<div class="setting-row"><div><div class="bold small" style="color:var(--bad)">Banned</div><div class="tiny faint">Blocks login and stops all files until unbanned</div></div><label class="switch"><input type="checkbox" id="fBan" ' + (p.banned ? 'checked' : '') + '><span></span></label></div>' +
    '<div class="field" style="margin-top:8px"><label>BAN REASON <span class="faint">(shown to the user on login)</span></label><input class="input" id="fBanWhy" value="' + FX.esc(p.ban_reason || '') + '" placeholder="optional"></div>');
}
function wireForm(m){
  const upd = () => { m.q('#cpuTxt').textContent = m.q('#fCpuOff').checked ? 'Unlimited' : m.q('#fCpu').value + '%'; m.q('#fCpu').disabled = m.q('#fCpuOff').checked; };
  m.q('#fCpu').oninput = upd; m.q('#fCpuOff').onchange = upd; upd();
  const life = m.q('#fLife'), days = m.q('#fDays'); life.onchange = () => { days.disabled = life.checked; if (m.q('#fDate')) m.q('#fDate').disabled = life.checked; if (m.q('#fAdd')) m.q('#fAdd').disabled = life.checked; }; life.onchange();
  const pr = m.q('#presets');
  if (pr) pr.onclick = e => {
    const s = e.target.closest('.pill'); if (!s) return;
    pr.querySelectorAll('.pill').forEach(x => x.classList.toggle('on', x === s));
    const d = PRESETS[s.dataset.p]; if (!d) return;
    m.q('#fPlan').value = d.plan; m.q('#fFiles').value = d.max_files; m.q('#fRam').value = d.ram_mb; m.q('#fDisk').value = d.disk_mb;
    m.q('#fCpu').value = d.cpu_limit; m.q('#fCpuOff').checked = false; m.q('#fDays').value = d.days; m.q('#fLife').checked = false; life.onchange(); upd();
  };
}
function readForm(m, creating){
  const g = s => m.q(s), b = {
    name: g('#fName').value, plan: g('#fPlan').value, note: g('#fNote').value,
    max_files: +g('#fFiles').value, ram_mb: +g('#fRam').value, disk_mb: +g('#fDisk').value,
    cpu_limit: g('#fCpuOff').checked ? 0 : +g('#fCpu').value, lifetime: g('#fLife').checked
  };
  if (!b.lifetime && g('#fDays').value) b.days = +g('#fDays').value;
  if (creating) b.count = +g('#fCount').value; else { b.suspended = g('#fSusp').checked; b.banned = g('#fBan').checked; b.ban_reason = g('#fBanWhy').value; if (!b.lifetime && g('#fAdd').value) b.add_days = +g('#fAdd').value; if (!b.lifetime && g('#fDate').value && g('#fDate').value !== g('#fDate').defaultValue) { b.expiry_date = g('#fDate').value; delete b.days; delete b.add_days; } }
  return b;
}
function openCreate(){
  const m = FX.modal({title:'<i class="fas fa-ticket" style="color:#8b5cf6"></i> &nbsp;Generate registration code', size:'wide', body:formHtml(null, true),
    foot:'<button class="btn" data-c>Cancel</button><button class="btn btn-primary" data-s><i class="fas fa-wand-magic-sparkles"></i> Generate</button>'});
  wireForm(m); m.q('[data-c]').onclick = m.close;
  m.q('[data-s]').onclick = async () => {
    const j = await FX.api('/flexx/api/panels', {body:readForm(m, true)});
    if (j.status !== 'success') return FX.toast(j.msg, 'error');
    m.close(); load(); showCodes(j.panels);
  };
}
function showCodes(list){
  const all = list.map(p => p.code).join('\n');
  const m = FX.modal({title:'<i class="fas fa-circle-check" style="color:#e879f9"></i> &nbsp;' + list.length + ' code' + (list.length > 1 ? 's' : '') + ' created',
    body:'<p class="small muted mb2">Send the code to your customer. They open <b class="mono" style="color:#e879f9">' + FX.esc(HOST) + '/login</b> and paste it.</p>' +
      list.map(p => '<div class="codebox mb1"><code>' + FX.esc(p.code) + '</code><span class="tiny muted">' + FX.esc(p.name || '') + '</span><button class="btn btn-xs" data-c="' + FX.esc(p.code) + '"><i class="fas fa-copy"></i></button></div>').join(''),
    foot:'<button class="btn" data-all><i class="fas fa-copy"></i> Copy all</button><button class="btn btn-primary" data-d>Done</button>'});
  m.el.addEventListener('click', e => { const b = e.target.closest('[data-c]'); if (b && b.dataset.c) FX.copy(b.dataset.c); });
  m.q('[data-all]').onclick = () => FX.copy(all, 'All codes copied!'); m.q('[data-d]').onclick = m.close;
}
function openEdit(p){
  const m = FX.modal({title:'<i class="fas fa-sliders" style="color:#8b5cf6"></i> &nbsp;Edit · ' + FX.esc(p.name || p.code), size:'wide', body:formHtml(p, false),
    foot:'<button class="btn" data-c>Cancel</button><button class="btn btn-primary" data-s><i class="fas fa-floppy-disk"></i> Save</button>'});
  wireForm(m); m.q('[data-c]').onclick = m.close;
  m.q('[data-s]').onclick = async () => {
    const j = await FX.api('/flexx/api/panels/' + p.id, {method:'PUT', body:readForm(m, false)});
    if (j.status !== 'success') return FX.toast(j.msg, 'error');
    FX.toast('Saved', 'success'); m.close(); load();
  };
}

/* ---------- site customization ---------- */
async function loadSite(){
  const j = await FX.api('/flexx/api/site', {loginUrl:'/flexx'}); if (j.status !== 'success') return;
  SITE = j.site; const s = SITE;
  $('sBrand').value = s.brand; $('sTag').value = s.tagline; $('sHeroT').value = s.hero_title; $('sHeroS').value = s.hero_sub; $('sAnn').value = s.announcement || '';
  $('lBot').value = s.links.bot; $('lSup').value = s.links.support; $('lCh').value = s.links.channel; $('lGr').value = s.links.group;
  $('statEd').innerHTML = [0, 1, 2].map(i => { const x = s.stats[i] || {value:'', label:''}; return '<div class="two" style="grid-template-columns:110px 1fr;margin-bottom:8px"><input class="input" data-sv="' + i + '" value="' + FX.esc(x.value) + '" placeholder="500+"><input class="input" data-sl="' + i + '" value="' + FX.esc(x.label) + '" placeholder="Active panels"></div>'; }).join('');
  renderPlans(s.plans);
}
function planCard(p, i){
  return '<div class="plan-ed" data-i="' + i + '"><button class="btn btn-xs btn-danger" style="position:absolute;right:12px;top:12px" data-rm title="Remove"><i class="fas fa-trash"></i></button>' +
    '<div class="flex gap1 mb1"><input class="input" style="width:64px;text-align:center" data-k="icon" value="' + FX.esc(p.icon) + '" placeholder="⭐"><input class="input" data-k="name" value="' + FX.esc(p.name) + '" placeholder="Plan name" style="margin-right:34px"></div>' +
    '<div class="two mb1"><input class="input" data-k="sub" value="' + FX.esc(p.sub) + '" placeholder="Subtitle"><input class="input" data-k="price" value="' + FX.esc(p.price) + '" placeholder="$5 (display text)"></div>' +
    '<textarea class="textarea" data-k="features" style="min-height:90px;font-family:inherit" placeholder="One feature per line">' + FX.esc((p.features || []).join('\n')) + '</textarea>' +
    '<div class="two mt1"><input class="input" data-k="cta" value="' + FX.esc(p.cta) + '" placeholder="Button text"><input class="input" data-k="link" value="' + FX.esc(p.link) + '" placeholder="https://... (manual fallback link)"></div>' +
    '<div class="tiny faint mt2 mb1">Auto checkout (0 = not sold online)</div>' +
    '<div class="three mb1"><div class="field"><label>AMOUNT</label><input class="input" type="number" min="0" data-k="amount" data-num="1" value="' + (p.amount || 0) + '"></div>' +
    '<div class="field"><label>DAYS</label><input class="input" type="number" min="0" data-k="duration_days" data-num="1" value="' + (p.duration_days || 0) + '"></div>' +
    '<div class="field"><label>SERVERS</label><input class="input" type="number" min="0" data-k="max_files" data-num="1" value="' + (p.max_files || 0) + '"></div></div>' +
    '<div class="three mb1"><div class="field"><label>RAM MB</label><input class="input" type="number" min="0" data-k="ram_mb" data-num="1" value="' + (p.ram_mb || 0) + '"></div>' +
    '<div class="field"><label>DISK MB</label><input class="input" type="number" min="0" data-k="disk_mb" data-num="1" value="' + (p.disk_mb || 0) + '"></div>' +
    '<div class="field"><label>CPU %</label><input class="input" type="number" min="0" max="100" data-k="cpu_limit" data-num="1" value="' + (p.cpu_limit || 0) + '"></div></div>' +
    '<div class="setting-row" style="border:0;padding:10px 0 0"><span class="small muted">Highlight as "Most popular"</span><label class="switch"><input type="checkbox" data-k="featured" ' + (p.featured ? 'checked' : '') + '><span></span></label></div></div>';
}
function readPlans(){
  return [...document.querySelectorAll('#planEd .plan-ed')].map(c => { const o = {}; c.querySelectorAll('[data-k]').forEach(el => o[el.dataset.k] = el.type === 'checkbox' ? el.checked : el.dataset.num ? (+el.value || 0) : el.value); return o; });
}
function renderPlans(list){ $('planEd').innerHTML = list.map(planCard).join('') || '<div class="empty" style="grid-column:1/-1">No plans. Click “Add plan”.</div>'; }
$('planEd').addEventListener('click', e => { const b = e.target.closest('[data-rm]'); if (!b) return; const l = readPlans(); l.splice(+b.closest('.plan-ed').dataset.i, 1); renderPlans(l); });
function addPlan(){ const l = readPlans(); if (l.length >= 6) return FX.toast('Maximum 6 plans', 'warning'); l.push({icon:'🚀', name:'New plan', sub:'', price:'$0', features:[], cta:'Get Started', link:'', featured:false, amount:0, duration_days:0, max_files:0, ram_mb:0, disk_mb:0, cpu_limit:0}); renderPlans(l); }
async function saveSite(){
  const body = {brand:$('sBrand').value, tagline:$('sTag').value, hero_title:$('sHeroT').value, hero_sub:$('sHeroS').value, announcement:$('sAnn').value,
    links:{bot:$('lBot').value, support:$('lSup').value, channel:$('lCh').value, group:$('lGr').value},
    stats:[0, 1, 2].map(i => ({value:document.querySelector('[data-sv="' + i + '"]').value, label:document.querySelector('[data-sl="' + i + '"]').value})),
    plans:readPlans()};
  const j = await FX.api('/flexx/api/site', {body});
  FX.toast(j.status === 'success' ? 'Site updated — live now' : j.msg, j.status === 'success' ? 'success' : 'error');
  if (j.status === 'success') SITE = j.site;
}

/* ---------- security ---------- */
async function changePin(){
  if ($('pNew').value !== $('pNew2').value) return FX.toast('New PINs do not match', 'error');
  const j = await FX.api('/flexx/api/pin', {body:{current:$('pCur').value, new:$('pNew').value}});
  FX.toast(j.status === 'success' ? j.msg : j.msg, j.status === 'success' ? 'success' : 'error');
  if (j.status === 'success') ['pCur', 'pNew', 'pNew2'].forEach(i => $(i).value = '');
}
async function genKey(){
  if (API_KEY && !await FX.confirm({title:'Rotate API key?', text:'The old key stops working — update your bot.', ok:'Rotate', danger:true})) return;
  const j = await FX.api('/flexx/api/apikey', {body:{}}); if (j.status === 'success') { FX.toast('New API key generated', 'success'); load(); }
}
async function offKey(){ await FX.api('/flexx/api/apikey', {body:{disable:true}}); FX.toast('Public API disabled', 'warning'); load(); }


/* ---------- manual payments ---------- */
let MREQ = [], MSET = null;
async function loadManualAdmin(){
  const j = await FX.api('/flexx/api/manual', {loginUrl:'/flexx', quiet:true}); if (j.status !== 'success') return;
  MREQ = j.requests; MSET = j.settings; renderManualAdmin(); renderMethods();
  $('mInstr').value = MSET.instructions || ''; $('mOn').checked = !!MSET.enabled;
  const mc = $('mCnt'); mc.textContent = j.pending; mc.style.display = j.pending ? '' : 'none';
}
function renderManualAdmin(){
  const f = $('mFlt').value, list = MREQ.filter(r => f === 'all' || r.status === f), cu = WSET.currency || '৳';
  $('mBody').innerHTML = list.length ? list.map(r => '<tr data-id="' + r.id + '"><td><div class="bold">' + FX.esc(r.name || 'Unnamed') + '</div><div class="tiny muted">' + FX.esc(r.email || r.sid) + '</div></td>' +
    '<td>' + (r.kind === 'plan' ? '<span class="badge b-info">' + FX.esc(r.plan) + ' plan</span>' : '<span class="badge b-mute">Add money</span>') + '<div class="tiny faint mt1">' + FX.esc((r.created || '').replace('T', ' ').slice(0, 16)) + '</div></td>' +
    '<td class="bold">' + cu + (+r.amount).toFixed(2) + '</td>' +
    '<td><div class="bold small">' + FX.esc(r.method) + '</div><div class="tiny mono muted">' + FX.esc(r.trx) + '</div><div class="tiny faint">from ' + FX.esc(r.sender) + '</div></td>' +
    '<td>' + (r.status === 'approved' ? '<span class="badge b-ok">Approved</span>' : r.status === 'pending' ? '<span class="badge b-warn">Pending</span>' : '<span class="badge b-bad">Rejected</span>') + (r.reason ? '<div class="tiny faint">' + FX.esc(r.reason) + '</div>' : '') + '</td>' +
    '<td>' + (r.status === 'pending' ? '<div class="ux"><button class="btn btn-sm btn-ok" data-m="approve"><i class="fas fa-check"></i> Approve</button><button class="btn btn-sm btn-danger" data-m="reject"><i class="fas fa-xmark"></i></button></div>' : '') + '</td></tr>').join('')
    : '<tr><td colspan="6"><div class="empty" style="padding:30px"><i class="fas fa-inbox"></i>No requests here.</div></td></tr>';
}
$('mBody').addEventListener('click', async e => {
  const b = e.target.closest('button[data-m]'); if (!b) return; const id = b.closest('tr').dataset.id, r = MREQ.find(x => x.id === id), a = b.dataset.m;
  let body = {};
  if (a === 'approve') { if (!await FX.confirm({title:'Approve ' + (WSET.currency || '৳') + r.amount + '?', text:'Check that the money really arrived (TrxID ' + FX.esc(r.trx) + ' from ' + FX.esc(r.sender) + '). This ' + (r.kind === 'plan' ? 'activates the plan' : 'adds the amount to the wallet') + ' immediately.', ok:'Approve'})) return; }
  else { const why = await FX.prompt({title:'Reject request', label:'Reason (shown to the user)', ok:'Reject'}); if (why === null) return; body = {reason: why}; }
  const j = await FX.api('/flexx/api/manual/' + id + '/' + a, {body});
  FX.toast(j.status === 'success' ? (a === 'approve' ? 'Approved' : 'Rejected') : j.msg, j.status === 'success' ? 'success' : 'error'); loadManualAdmin(); load();
});
function methodRow(m){
  return '<div class="mrow2" data-mr><input class="input" data-k="name" placeholder="Name (bKash)" value="' + FX.esc(m.name || '') + '"><input class="input mono" data-k="number" placeholder="Number" value="' + FX.esc(m.number || '') + '"><input class="input" data-k="type" placeholder="Send Money / Personal" value="' + FX.esc(m.type || 'Send Money') + '"><input type="color" data-k="color" value="' + FX.esc(m.color || '#8b5cf6') + '"><button class="btn btn-sm btn-danger" onclick="this.closest(\'[data-mr]\').remove()"><i class="fas fa-trash"></i></button></div>';
}
function renderMethods(){ $('mMeths').innerHTML = (MSET.methods || []).map(methodRow).join(''); }
function addMethod(){ $('mMeths').insertAdjacentHTML('beforeend', methodRow({})); }
async function saveManualSettings(){
  const methods = [...document.querySelectorAll('#mMeths [data-mr]')].map(r => { const o = {}; r.querySelectorAll('[data-k]').forEach(i => o[i.dataset.k] = i.value.trim()); return o; }).filter(m => m.name);
  const j = await FX.api('/flexx/api/manual_settings', {body:{methods, instructions:$('mInstr').value, enabled:$('mOn').checked}});
  FX.toast(j.status === 'success' ? 'Saved' : j.msg, j.status === 'success' ? 'success' : 'error'); if (j.status === 'success') { MSET = j.settings; renderMethods(); }
}

/* ---------- broadcast / set password ---------- */
async function sendBroadcast(){
  const t = $('bcText').value.trim(); if (!t) return FX.toast('Write a message first', 'warning');
  if (!await FX.confirm({title:'Send to all users?', text:'Everyone will see this in their notification bell.', ok:'Send'})) return;
  const j = await FX.api('/flexx/api/broadcast', {body:{text:t}});
  FX.toast(j.status === 'success' ? 'Sent to ' + j.sent + ' users' : j.msg, j.status === 'success' ? 'success' : 'error'); if (j.status === 'success') $('bcText').value = '';
}
function openPw(p){
  const m = FX.modal({title:'<i class="fas fa-key" style="color:var(--sky)"></i> &nbsp;Set login password', body:
    '<p class="small muted mb2">' + FX.esc(p.name || p.code) + (p.email ? ' · ' + FX.esc(p.email) : '') + '</p>' +
    (p.email ? '' : '<div class="field"><label>EMAIL (required for login)</label><input class="input" id="pwEmail" type="email" placeholder="user@example.com"></div>') +
    '<div class="field"><label>NEW PASSWORD</label><input class="input" id="pwNew" type="text" placeholder="min 6 characters" autocomplete="off"></div>',
    foot:'<button class="btn" data-no>Cancel</button><button class="btn btn-primary" data-go>Save</button>'});
  m.q('[data-no]').onclick = m.close;
  m.q('[data-go]').onclick = async () => {
    const body = {password:m.q('#pwNew').value}; if (!p.email) body.email = m.q('#pwEmail').value.trim();
    const j = await FX.api('/flexx/api/panels/' + p.id + '/password', {body});
    FX.toast(j.status === 'success' ? j.msg : j.msg, j.status === 'success' ? 'success' : 'error'); if (j.status === 'success') { m.close(); load(); }
  };
}

/* ---------- payments / gateway ---------- */
async function loadGateway(){
  const j = await FX.api('/flexx/api/gateway'); if (j.status !== 'success') return;
  $('gBrand').value = j.gateway.brand_key || ''; $('gUrl').value = j.gateway.gateway_url || '';
  $('gApi').value = j.gateway.api_url || ''; $('gVerify').value = j.gateway.verify_url || '';
}
async function saveGateway(){
  const j = await FX.api('/flexx/api/gateway', {body:{brand_key:$('gBrand').value.trim(), gateway_url:$('gUrl').value.trim(), verify_url:$('gVerify').value.trim(), api_url:$('gApi').value.trim()}});
  FX.toast(j.status === 'success' ? 'Gateway saved' : j.msg, j.status === 'success' ? 'success' : 'error');
}
function payStatusBadge(s){ return s === 'success' ? '<span class="badge b-ok">Paid</span>' : s === 'pending' ? '<span class="badge b-warn">Pending</span>' : '<span class="badge b-bad">' + FX.esc(s) + '</span>'; }
async function loadPayments(){
  loadGateway();
  const j = await FX.api('/flexx/api/payments'); if (j.status !== 'success') return;
  const b = $('payBody');
  if (!j.payments.length) { b.innerHTML = '<tr><td colspan="6" class="small muted" style="padding:16px">No payments yet.</td></tr>'; return; }
  b.innerHTML = j.payments.map(p => '<tr>' +
    '<td><div class="bold">' + FX.esc(p.plan_name) + '</div><div class="tiny muted mono">' + FX.esc(p.trx_id) + '</div></td>' +
    '<td>' + FX.esc(String(p.amount)) + '</td>' +
    '<td>' + payStatusBadge(p.status) + '</td>' +
    '<td>' + (p.code ? '<span class="mono small">' + FX.esc(p.code) + '</span>' : '<span class="tiny faint">—</span>') + '</td>' +
    '<td class="tiny muted">' + FX.esc(p.created || '') + '</td>' +
    '<td>' + (p.status !== 'success' ? '<button class="btn btn-xs btn-primary" onclick="approvePayment(\'' + p.trx_id + '\')"><i class="fas fa-check"></i> Mark paid</button>' : '') + '</td>' +
    '</tr>').join('');
}
async function approvePayment(trx){
  if (!await FX.confirm({title:'Mark this payment as paid?', text:'Only do this if you have confirmed the money was received outside the automatic check. This activates the plan immediately.', ok:'Mark paid'})) return;
  const j = await FX.api('/flexx/api/payments/' + trx + '/approve', {body:{}});
  FX.toast(j.status === 'success' ? 'Activated' : j.msg, j.status === 'success' ? 'success' : 'error');
  loadPayments();
}

/* ---------- wallet & redeem codes ---------- */
let REDEEM = [], RSTATS = {}, WSET = {currency:'৳', min_add:10, max_add:10000};
const cur = () => WSET.currency || '৳';
const fm = v => cur() + (Number(v) || 0).toFixed(2);
async function loadRedeem(){
  const j = await FX.api('/flexx/api/redeem', {loginUrl:'/flexx', quiet:true}); if (j.status !== 'success') return;
  REDEEM = j.codes || []; RSTATS = j.stats || {}; WSET = j.settings || WSET;
  $('rActive').textContent = RSTATS.active_codes || 0; $('rTotal').textContent = RSTATS.codes || 0;
  $('rRedeemed').textContent = fm(RSTATS.redeemed_total); $('rHeld').textContent = fm(RSTATS.total_balance);
  $('wlTotal').textContent = fm(RSTATS.total_balance); $('wlCount').textContent = RSTATS.wallets || 0;
  const act = document.activeElement;
  if (!['wMin','wMax','wCur'].includes(act && act.id)) { $('wMin').value = WSET.min_add; $('wMax').value = WSET.max_add; $('wCur').value = WSET.currency; }
  renderRedeem(); renderWallet();
}
function stBadge(s){ return s === 'active' ? '<span class="badge b-ok">Active</span>' : s === 'used up' ? '<span class="badge b-warn">Used up</span>' : s === 'expired' ? '<span class="badge b-bad">Expired</span>' : '<span class="badge b-bad">Disabled</span>'; }
function renderRedeem(){
  const q = $('rq').value.trim().toLowerCase(), f = $('rflt').value;
  const list = REDEEM.filter(r => (f === 'all' || r.status === f) && (!q || (r.code + ' ' + (r.note || '')).toLowerCase().includes(q)));
  $('rcount').textContent = list.length + ' of ' + REDEEM.length + ' codes';
  $('rbody').innerHTML = list.length ? list.map(r =>
    '<tr class="' + (r.status !== 'active' ? 'dim' : '') + '" data-k="' + FX.esc(r.key) + '">' +
    '<td><span class="rcode" data-r="copy" title="Copy">' + FX.esc(r.code) + ' <i class="fas fa-copy tiny"></i></span>' + (r.note ? '<div class="tiny faint">' + FX.esc(r.note) + '</div>' : '') + '</td>' +
    '<td><span class="amt">' + fm(r.amount) + '</span></td>' +
    '<td>' + r.used_count + ' / ' + r.max_uses + '</td>' +
    '<td>' + (r.expires ? r.expires.replace('T', ' ').slice(0, 16) : '<span class="faint">never</span>') + '</td>' +
    '<td>' + stBadge(r.status) + '</td>' +
    '<td><div class="ux"><button class="btn btn-sm" data-r="users" title="Who used it"><i class="fas fa-users"></i></button>' +
    '<button class="btn btn-sm" data-r="toggle" title="' + (r.active ? 'Disable' : 'Enable') + '"><i class="fas ' + (r.active ? 'fa-pause' : 'fa-play') + '"></i></button>' +
    '<button class="btn btn-sm btn-danger" data-r="del" title="Delete"><i class="fas fa-trash"></i></button></div></td></tr>'
  ).join('') : '<tr><td colspan="6"><div class="empty" style="padding:30px"><i class="fas fa-gift"></i>No redeem codes yet.</div></td></tr>';
}
$('rq').oninput = renderRedeem; $('rflt').onchange = renderRedeem;
$('rbody').addEventListener('click', async e => {
  const b = e.target.closest('[data-r]'); if (!b) return;
  const tr = b.closest('tr'), key = tr.dataset.k, r = REDEEM.find(x => x.key === key); if (!r) return;
  const a = b.dataset.r;
  if (a === 'copy') return FX.copy(r.code, 'Code copied');
  if (a === 'toggle') { const j = await FX.api('/flexx/api/redeem/' + encodeURIComponent(key), {method:'PUT', body:{active:!r.active}}); if (j.status !== 'success') return FX.toast(j.msg || 'Failed', 'error'); FX.toast(r.active ? 'Code disabled' : 'Code enabled', 'success', 1600); return loadRedeem(); }
  if (a === 'del') {
    if (!await FX.confirm({title:'Delete ' + FX.esc(r.code) + '?', text:'This code will stop working immediately. Money already added to wallets is not affected.', ok:'Delete', danger:true})) return;
    await FX.api('/flexx/api/redeem/' + encodeURIComponent(key), {method:'DELETE', body:{}}); FX.toast('Deleted', 'success', 1600); return loadRedeem();
  }
  if (a === 'users') {
    FX.modal({title:'Used by · ' + FX.esc(r.code), body: r.used.length ? r.used.slice().reverse().map(u => '<div class="hrow"><b>' + FX.esc(u.name || 'Unnamed') + '</b><span class="muted">' + FX.esc((u.at || '').replace('T', ' ').slice(0, 16)) + '</span></div>').join('') : '<div class="empty"><i class="fas fa-user-clock"></i>Not used yet.</div>'});
  }
});
async function createRedeem(){
  const body = {amount:$('rAmt').value, count:$('rCount').value, max_uses:$('rUses').value, expiry_days:$('rDays').value, custom:$('rCustom').value, note:$('rNote').value};
  if (!(+body.amount > 0)) return FX.toast('Enter the amount per code', 'warning');
  const b = $('rBtn'); b.disabled = true;
  const j = await FX.api('/flexx/api/redeem', {body}); b.disabled = false;
  if (j.status !== 'success') return FX.toast(j.msg || 'Could not create codes', 'error');
  const codes = j.codes.map(c => c.code);
  const m = FX.modal({title:'<i class="fas fa-circle-check" style="color:var(--ok)"></i> ' + codes.length + ' code' + (codes.length > 1 ? 's' : '') + ' created',
    body:'<div class="small muted mb2">' + fm(j.codes[0].amount) + ' each · ' + j.codes[0].max_uses + ' use(s) per code</div><div class="gen-list">' + codes.map(c => FX.esc(c)).join('<br>') + '</div>',
    foot:'<button class="btn" data-c>Close</button><button class="btn btn-primary" data-cp><i class="fas fa-copy"></i> Copy all</button>'});
  m.q('[data-c]').onclick = m.close; m.q('[data-cp]').onclick = () => FX.copy(codes.join('\n'), 'Copied ' + codes.length + ' code(s)');
  $('rCustom').value = ''; $('rNote').value = ''; loadRedeem();
}
async function saveWalletSettings(){
  const j = await FX.api('/flexx/api/wallet_settings', {body:{min_add:$('wMin').value, max_add:$('wMax').value, currency:$('wCur').value}});
  if (j.status !== 'success') return FX.toast(j.msg || 'Could not save', 'error');
  FX.toast('Wallet settings saved', 'success', 1800); loadRedeem();
}
function renderWallet(){
  const q = $('wq').value.trim().toLowerCase(), so = $('wsort').value;
  const list = PANELS.filter(p => !q || (p.name + ' ' + p.code + ' ' + p.plan).toLowerCase().includes(q));
  list.sort(so === 'name' ? (a, b) => (a.name || '~').localeCompare(b.name || '~') : so === 'created' ? (a, b) => b.created.localeCompare(a.created) : (a, b) => (b.wallet || 0) - (a.wallet || 0));
  $('wcount').textContent = list.length + ' of ' + PANELS.length + ' users';
  $('wbody').innerHTML = list.length ? list.map(p =>
    '<tr data-id="' + p.id + '"><td><div class="bold">' + FX.esc(p.name || 'Unnamed') + '</div><div class="tiny muted mono">' + FX.esc(p.code) + ' · ' + FX.esc(p.plan) + '</div></td>' +
    '<td><span class="amt ' + ((p.wallet || 0) > 0 ? 'pos' : '') + '">' + fm(p.wallet) + '</span></td>' +
    '<td><div class="ux"><button class="btn btn-sm" data-w="hist" title="History"><i class="fas fa-clock-rotate-left"></i></button><button class="btn btn-sm btn-primary" data-w="adj"><i class="fas fa-plus-minus"></i> Adjust</button></div></td></tr>'
  ).join('') : '<tr><td colspan="3"><div class="empty" style="padding:30px"><i class="fas fa-wallet"></i>No users match.</div></td></tr>';
}
$('wq').oninput = renderWallet; $('wsort').onchange = renderWallet;
$('wbody').addEventListener('click', async e => {
  const b = e.target.closest('[data-w]'); if (!b) return;
  const p = PANELS.find(x => x.id === b.closest('tr').dataset.id); if (!p) return;
  if (b.dataset.w === 'hist') {
    const j = await FX.api('/flexx/api/panels/' + p.id + '/wallet'); if (j.status !== 'success') return FX.toast(j.msg || 'Failed', 'error');
    return FX.modal({title:'Wallet · ' + FX.esc(p.name || p.code), body:'<div class="small muted mb2">Balance: <b>' + fm(j.balance) + '</b></div>' + (j.history.length ? j.history.map(t =>
      '<div class="hrow"><div><div class="bold">' + FX.esc(t.note || t.kind) + '</div><div class="tiny faint">' + FX.esc((t.t || '').replace('T', ' ').slice(0, 16)) + '</div></div><div style="text-align:right"><div class="amt ' + (t.amount >= 0 ? 'pos' : 'neg') + '">' + (t.amount >= 0 ? '+' : '−') + fm(Math.abs(t.amount)) + '</div><div class="tiny faint">' + fm(t.balance) + '</div></div></div>').join('') : '<div class="empty"><i class="fas fa-receipt"></i>No transactions yet.</div>')});
  }
  const m = FX.modal({title:'Adjust wallet · ' + FX.esc(p.name || p.code),
    body:'<div class="small muted mb2">Current balance: <b>' + fm(p.wallet) + '</b></div><div class="field"><label>AMOUNT <span class="faint">(use − to deduct)</span></label><input class="input mono" type="number" step="0.01" id="adjAmt" placeholder="10 or -5"></div><div class="field" style="margin:0"><label>NOTE <span class="faint">(shown to the user)</span></label><input class="input" id="adjNote" maxlength="80" placeholder="optional"></div>',
    foot:'<button class="btn" data-c>Cancel</button><button class="btn btn-primary" data-ok><i class="fas fa-check"></i> Apply</button>'});
  m.q('[data-c]').onclick = m.close; setTimeout(() => m.q('#adjAmt').focus(), 50);
  m.q('[data-ok]').onclick = async () => {
    const amount = m.q('#adjAmt').value; if (!amount || +amount === 0) return FX.toast('Enter an amount', 'warning');
    const j = await FX.api('/flexx/api/panels/' + p.id + '/wallet', {body:{amount, note:m.q('#adjNote').value}});
    if (j.status !== 'success') return FX.toast(j.msg || 'Failed', 'error');
    m.close(); FX.toast('Balance is now ' + fm(j.balance), 'success', 2000); load();
  };
});

/* ---------- referrals ---------- */
async function loadReferrals(){
  const j = await FX.api('/flexx/api/referrals', {loginUrl:'/flexx', quiet:true}); if (j.status !== 'success') return;
  $('fReferrals').textContent = j.stats.referrals; $('fReferrers').textContent = j.stats.referrers; $('fPaid').textContent = fm(j.stats.paid);
  const act = document.activeElement;
  if (!['fReward'].includes(act && act.id)) { $('fReward').value = j.settings.reward; $('fEnabled').checked = !!j.settings.enabled; }
  $('fBody').innerHTML = j.top.length ? j.top.map((r, i) => '<tr><td><div class="bold">' + (i + 1) + '. ' + FX.esc(r.name) + '</div><div class="tiny muted mono">' + FX.esc(r.code) + '</div></td><td><b>' + r.count + '</b></td><td><span class="amt pos">' + fm(r.earned) + '</span></td></tr>').join('') : '<tr><td colspan="3"><div class="empty" style="padding:30px"><i class="fas fa-user-plus"></i>No referrals yet.</div></td></tr>';
}
async function saveReferral(){
  const j = await FX.api('/flexx/api/referral_settings', {body:{reward:$('fReward').value, enabled:$('fEnabled').checked}});
  if (j.status !== 'success') return FX.toast(j.msg || 'Could not save', 'error');
  FX.toast('Referral settings saved', 'success', 1800); loadReferrals();
}

/* ---------- google sign-in settings ---------- */
async function loadGoogle(){
  const j = await FX.api('/flexx/api/google_settings', {loginUrl:'/flexx', quiet:true}); if (j.status !== 'success') return;
  $('gOrigin').textContent = location.origin; if (document.activeElement !== $('gClient')) $('gClient').value = j.client_id || '';
  $('gInfo').textContent = j.client_id ? 'Enabled · ' + j.accounts + ' Google account(s)' : 'Disabled';
}
async function saveGoogle(){
  const j = await FX.api('/flexx/api/google_settings', {body:{client_id:$('gClient').value}});
  if (j.status !== 'success') return FX.toast(j.msg || 'Could not save', 'error');
  FX.toast(j.client_id ? 'Google sign-in enabled' : 'Google sign-in disabled', 'success', 1800); loadGoogle();
}

showTab(location.hash.slice(1));   // initial route (refresh keeps current page; no hash = Dashboard)
load(); setInterval(() => { if (!document.hidden && ['dashboard','codes','users','banned','wallet','redeem','referrals'].includes(tab) && !document.querySelector('.overlay')) load(); }, 6000);
</script>
</body>
</html>
''',
    'admin_login.html': r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="robots" content="noindex,nofollow">
<title>Admin | {{ site.brand }}</title>
{% include '_theme.html' %}
<style>
.dots{display:flex;gap:14px;justify-content:center;height:22px;margin:6px 0 18px}
.dots i{width:14px;height:14px;border-radius:50%;border:2px solid var(--line-2);transition:.2s}
.dots i.on{background:var(--grad);border-color:transparent;box-shadow:0 0 16px rgba(139,92,246,.8);transform:scale(1.15)}
.pad{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;max-width:290px;margin:0 auto 18px}
.pad button{height:62px;border-radius:20px;font-size:1.3rem;font-weight:600;background:rgba(255,255,255,.05);border:1px solid var(--line);transition:.18s}
.pad button:hover{border-color:var(--sky);background:rgba(139,92,246,.12);box-shadow:0 0 22px rgba(139,92,246,.25)}
.pad button:active{transform:scale(.93)}
.pad button.sub{font-size:1rem;color:var(--muted)}
.shake{animation:shake .45s}
@keyframes shake{20%,60%{transform:translateX(-9px)}40%,80%{transform:translateX(9px)}}
</style>
</head>
<body>
<div class="auth-wrap">
  <div class="auth rise {% if error %}shake{% endif %}">
    <div class="center" style="margin-bottom:1.2rem">
      <div class="mark" style="width:64px;height:64px;border-radius:22px;font-size:1.6rem;margin:0 auto 14px"><i class="fas fa-shield-halved"></i></div>
      <div class="logo" style="font-size:1.3rem">ADMIN ACCESS</div>
      <p class="muted small mt1">Enter your PIN to continue</p>
    </div>

    {% if error %}
    <div class="alert bad"><i class="fas fa-triangle-exclamation"></i><span>{{ error }}</span></div>
    {% endif %}

    <form method="post" id="f" autocomplete="off">
      <input type="hidden" name="pin" id="pin">
      <div class="dots" id="dots"></div>
      <div class="pad" id="pad"></div>
      <button class="btn btn-primary btn-block" style="padding:.95rem;border-radius:16px" type="submit"><i class="fas fa-lock-open"></i> Unlock</button>
    </form>
    <p class="center tiny faint mt2"><a href="/" style="transition:.2s" onmouseover="this.style.color='#e879f9'" onmouseout="this.style.color=''"><i class="fas fa-arrow-left"></i> Back to site</a></p>
  </div>
</div>
<script>
(function(){
  let pin='';const MAX=8;
  const dots=document.getElementById('dots'),pad=document.getElementById('pad'),hid=document.getElementById('pin'),form=document.getElementById('f');
  function draw(){
    const n=Math.max(4,pin.length);
    dots.innerHTML='';
    for(let i=0;i<n;i++){const d=document.createElement('i');if(i<pin.length)d.className='on';dots.appendChild(d)}
    hid.value=pin;
  }
  function add(d){if(pin.length<MAX){pin+=d;draw()}}
  function back(){pin=pin.slice(0,-1);draw()}
  ['1','2','3','4','5','6','7','8','9','C','0','⌫'].forEach(k=>{
    const b=document.createElement('button');b.type='button';b.textContent=k;
    if(k==='C'||k==='⌫')b.className='sub';
    b.onclick=()=>{if(k==='C'){pin='';draw()}else if(k==='⌫')back();else add(k)};
    pad.appendChild(b);
  });
  document.addEventListener('keydown',e=>{
    if(/^[0-9]$/.test(e.key))add(e.key);
    else if(e.key==='Backspace')back();
  });
  form.addEventListener('submit',e=>{if(!pin){e.preventDefault()}});
  draw();
})();
</script>
</body>
</html>
''',
    'dashboard.html': r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="robots" content="noindex,nofollow">
<title>Dashboard | {{ site.brand }}</title>
{% include '_theme.html' %}
<style>
.page{padding:18px 0 70px}
.page-head{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:14px}
.page-head h2{font-size:1.15rem;font-weight:800;display:flex;align-items:center;gap:.6rem}
.page-head h2 i{color:var(--sky)}
.back{display:inline-flex;align-items:center;gap:.5rem;font-size:.8rem;font-weight:600;color:var(--muted);transition:.2s;margin-bottom:12px}
.back:hover{color:#e879f9}

/* resources */
.res-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
@media(max-width:860px){.res-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
.res{padding:14px 16px;border-radius:18px;background:rgba(255,255,255,.035);border:1px solid var(--line);min-width:0}
.res .top{display:flex;justify-content:space-between;align-items:center;gap:6px;font-size:.64rem;color:var(--muted);font-weight:700;letter-spacing:.07em;text-transform:uppercase;margin-bottom:8px}
.res .top i{color:var(--sky);font-size:.85rem}
.res .val{font-size:1.2rem;font-weight:800;line-height:1.15;white-space:nowrap}
.res .of{font-size:.7rem;color:var(--muted);margin:2px 0 10px;white-space:nowrap}
@media(max-width:420px){.res{padding:12px}.res .val{font-size:1.05rem}}

/* server cards */
.srv{display:flex;flex-direction:column;gap:14px;padding:18px;border-radius:22px;background:rgba(255,255,255,.035);border:1px solid var(--line);transition:.25s}
.srv:hover{border-color:var(--line-2)}
.srv.run{border-color:var(--ok-line);background:linear-gradient(120deg,rgba(74,222,128,.07),rgba(255,255,255,.02))}
.srv-top{display:flex;align-items:center;gap:13px;min-width:0}
.srv .ico{width:48px;height:48px;border-radius:16px;display:grid;place-items:center;font-size:1.3rem;flex:none;color:var(--sky);background:linear-gradient(145deg,rgba(217,70,239,.2),rgba(244,63,94,.1));box-shadow:inset 0 0 0 1px rgba(167,139,250,.28)}
.srv.run .ico{color:var(--ok);background:var(--ok-bg);box-shadow:inset 0 0 0 1px var(--ok-line)}
.srv-name{font-weight:700;font-size:1rem;line-height:1.25}
.metrics{display:flex;gap:8px;flex-wrap:wrap}
.metrics span{display:inline-flex;align-items:center;gap:.4rem;padding:.3rem .65rem;border-radius:999px;font-size:.7rem;color:var(--muted);background:rgba(255,255,255,.04);border:1px solid var(--line);white-space:nowrap}
.metrics b{color:var(--text);font-weight:600}.metrics i{color:var(--sky)}
.srv-btns{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.srv-btns .btn{width:100%;padding:.75rem .5rem}
.srv-btns.three{grid-template-columns:repeat(3,1fr)}
@media(min-width:700px){.srv-list{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}}
.srv-list{display:flex;flex-direction:column;gap:14px}
@media(min-width:700px){.srv-list{display:grid}}

/* tabs inside server */
.stabs{margin-top:14px}
.pill{display:inline-flex;align-items:center;gap:.4rem;padding:.55rem 1rem;border-radius:999px;font-size:.78rem;font-weight:600;border:1px solid var(--line);background:rgba(255,255,255,.04);cursor:pointer;transition:.2s;color:var(--muted)}
.pill:hover{color:#fff;border-color:var(--line-2)}.pill.on{color:#1e1033;background:var(--grad);border-color:transparent;box-shadow:0 6px 18px rgba(139,92,246,.35)}
.langs{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
.lang{display:flex;flex-direction:column;align-items:center;gap:6px;padding:14px 8px;border-radius:18px;background:rgba(255,255,255,.035);border:1px solid var(--line);cursor:pointer;transition:.2s;font-size:.78rem;font-weight:600;color:var(--muted)}
.lang i{font-size:1.5rem;color:var(--sky)}
.lang.on{border-color:var(--sky);background:rgba(139,92,246,.12);color:#fff;box-shadow:0 0 26px rgba(139,92,246,.22)}

/* files */
.frow{display:flex;align-items:center;gap:12px;padding:12px 6px;border-bottom:1px solid var(--line);cursor:pointer;transition:background .2s;border-radius:12px}
.frow:last-child{border-bottom:0}.frow:hover{background:rgba(139,92,246,.06)}
.frow .fi2{width:38px;height:38px;border-radius:12px;display:grid;place-items:center;flex:none;background:rgba(255,255,255,.05);font-size:1rem}
.frow .fn{font-size:.86rem;font-weight:600;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.frow .fm{font-size:.68rem;color:var(--faint)}
.dropzone{border:2px dashed transparent;transition:.2s}.dropzone.over{border-color:var(--sky);background:rgba(139,92,246,.06)}
.crumbs{font-size:.8rem;display:flex;flex-wrap:wrap;gap:6px;align-items:center}.crumbs a{color:var(--sky);cursor:pointer}.crumbs a:hover{text-decoration:underline}
.editor{width:100%;height:56vh;min-height:280px;background:#070a10;color:#a7f3d0;border:1px solid var(--line);border-radius:16px;padding:14px;font-family:var(--mono);font-size:.8rem;line-height:1.6;resize:none;outline:none;tab-size:4}
.editor:focus{border-color:var(--sky)}
.banner{display:flex;align-items:center;gap:12px;padding:12px 16px;border-radius:18px;margin-top:6px;font-size:.84rem;background:linear-gradient(120deg,rgba(139,92,246,.16),rgba(244,63,94,.06));border:1px solid var(--line-2)}
.banner i{color:var(--sky);flex:none}
.actsheet{display:flex;flex-direction:column;gap:8px}
.actsheet .btn{justify-content:flex-start;padding:.85rem 1rem;width:100%}
.actsheet .btn i{width:20px;text-align:center}
@media(max-width:560px){.console{height:52vh;padding:12px;font-size:.72rem}.page-head h2{font-size:1.02rem}.hide-m{display:none!important}}

/* plans */
.plan-card{display:flex;flex-direction:column;text-align:center;padding:26px 22px}
.plan-card.hot{background:linear-gradient(160deg,rgba(139,92,246,.18),rgba(255,255,255,.03))}
.plan-card.cur{box-shadow:0 0 0 2px var(--sky),var(--shadow)}
.plan-ic{font-size:2rem}.plan-name{font-size:1.1rem;font-weight:700;margin-top:4px}
.plan-amt{font-size:2.3rem;font-weight:800;margin:6px 0 16px;line-height:1}
.plan-ul{list-style:none;text-align:left;margin:0 0 22px;display:flex;flex-direction:column;gap:10px;font-size:.84rem;color:var(--muted);flex:1}
.plan-ul li i{color:var(--ok);margin-right:10px}
.plan-card .ribbon{position:absolute;top:-12px;left:50%;transform:translateX(-50%);padding:.28rem .8rem;border-radius:999px;font-size:.66rem;font-weight:800;letter-spacing:.08em;color:#1e1033;background:var(--grad);white-space:nowrap;z-index:2}
@media(max-width:900px){.plans-grid{grid-template-columns:minmax(0,1fr)!important}}

/* wallet */
.wallet-hero{position:relative;overflow:hidden;border-radius:28px;padding:26px 26px 24px;color:#fff;
  background:radial-gradient(120% 140% at 0% 0%,rgba(217,70,239,.38) 0%,rgba(244,63,94,.22) 38%,rgba(11,15,23,.9) 100%),linear-gradient(135deg,#2a1a3d,#0b0f17);
  border:1px solid rgba(167,139,250,.35);box-shadow:0 24px 60px rgba(244,63,94,.22),inset 0 1px 0 rgba(255,255,255,.18)}
.wallet-hero::before{content:"";position:absolute;right:-70px;top:-90px;width:260px;height:260px;border-radius:50%;background:radial-gradient(circle,rgba(167,139,250,.35),transparent 68%);pointer-events:none}
.wallet-hero::after{content:"";position:absolute;left:-40px;bottom:-110px;width:240px;height:240px;border-radius:50%;background:radial-gradient(circle,rgba(167,139,250,.18),transparent 70%);pointer-events:none}
.wallet-hero>*{position:relative;z-index:1}
.wallet-hero.pulse{animation:wpulse .9s ease}
@keyframes wpulse{0%{box-shadow:0 0 0 0 rgba(167,139,250,.55)}100%{box-shadow:0 0 0 34px rgba(167,139,250,0)}}
.wh-top{display:flex;justify-content:space-between;align-items:center;gap:10px;font-size:.72rem;letter-spacing:.12em;text-transform:uppercase;font-weight:700;color:rgba(224,242,254,.78)}
.wh-top i{margin-right:.5rem;color:#e879f9}
.wh-chip{width:38px;height:28px;border-radius:7px;background:linear-gradient(135deg,#f5d0fe,#c026d3);box-shadow:inset 0 0 0 1px rgba(255,255,255,.35);opacity:.9}
.wh-amt{display:flex;align-items:baseline;gap:6px;margin:22px 0 4px;font-weight:800;line-height:1;font-size:clamp(2.3rem,9vw,3.4rem);letter-spacing:-.02em}
.wh-amt .cur{font-size:.55em;color:#e879f9;font-weight:700}
.wh-sub{font-size:.8rem;color:rgba(224,242,254,.7)}
.wh-actions{display:flex;gap:10px;flex-wrap:wrap;margin-top:22px}
.wh-actions .btn{flex:1 1 150px}
.wgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
@media(max-width:760px){.wgrid{grid-template-columns:minmax(0,1fr)}}
.wcard-h{display:flex;align-items:center;gap:12px;margin-bottom:14px}
.wcard-h .ico{width:42px;height:42px;border-radius:14px;display:grid;place-items:center;flex:none;color:var(--sky);background:linear-gradient(145deg,rgba(217,70,239,.22),rgba(244,63,94,.1));box-shadow:inset 0 0 0 1px rgba(167,139,250,.3)}
.wcard-h b{display:block;font-size:1rem}.wcard-h span{font-size:.74rem;color:var(--muted)}
.qa{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin-bottom:12px}
.qa button{padding:.65rem .2rem;border-radius:14px;font-weight:700;font-size:.86rem;background:rgba(255,255,255,.04);border:1px solid var(--line);color:var(--text);cursor:pointer;transition:.2s}
.qa button:hover{border-color:var(--line-2);transform:translateY(-1px)}
.qa button.on{background:var(--grad);color:#1e1033;border-color:transparent;box-shadow:0 8px 22px rgba(139,92,246,.35)}
.amt-in{position:relative}
.amt-in .sym{position:absolute;left:16px;top:50%;transform:translateY(-50%);font-weight:800;color:var(--sky);pointer-events:none}
.amt-in .input{padding-left:36px;font-weight:700;font-size:1.05rem}
.rdm-in{font-family:var(--mono);letter-spacing:.14em;text-transform:uppercase;font-weight:700;text-align:center;font-size:1.02rem}
.tx{display:flex;align-items:center;gap:13px;padding:13px 4px;border-bottom:1px solid var(--line)}
.tx:last-child{border-bottom:0}
.tx .ti{width:40px;height:40px;border-radius:13px;display:grid;place-items:center;flex:none;font-size:.95rem}
.tx .ti.in{color:#86efac;background:var(--ok-bg)}.tx .ti.out{color:#fda4af;background:rgba(251,113,133,.12)}
.tx .tn{font-weight:600;font-size:.86rem;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tx .td{font-size:.7rem;color:var(--faint)}
.tx .ta{margin-left:auto;text-align:right;font-weight:800;font-size:.92rem;white-space:nowrap}
.tx .ta small{display:block;font-size:.66rem;font-weight:500;color:var(--faint)}
.tx .ta.pos{color:#6ee7b7}.tx .ta.neg{color:#fda4af}
.wchip{cursor:pointer;transition:.2s}.wchip:hover{color:#fff;border-color:var(--line-2)}.wchip i{color:var(--sky)}
/* referral */
.ref-hero{position:relative;overflow:hidden;border-radius:28px;padding:26px;color:#fff;
  background:radial-gradient(120% 140% at 100% 0%,rgba(167,139,250,.34) 0%,rgba(244,63,94,.2) 40%,rgba(11,15,23,.92) 100%),linear-gradient(135deg,#2a1a3d,#0b0f17);
  border:1px solid rgba(110,231,183,.3);box-shadow:0 24px 60px rgba(139,92,246,.18),inset 0 1px 0 rgba(255,255,255,.16)}
.ref-hero::before{content:"";position:absolute;left:-60px;top:-90px;width:240px;height:240px;border-radius:50%;background:radial-gradient(circle,rgba(167,139,250,.3),transparent 70%);pointer-events:none}
.ref-hero>*{position:relative;z-index:1}
.ref-hero h2{font-size:clamp(1.3rem,5vw,1.8rem);font-weight:800;line-height:1.2;margin:10px 0 6px}
.ref-hero h2 b{background:var(--grad-text);-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent;color:transparent}
.ref-badge{display:inline-flex;align-items:center;gap:8px;padding:.3rem .8rem;border-radius:999px;font-size:.68rem;font-weight:800;letter-spacing:.1em;text-transform:uppercase;background:rgba(167,139,250,.14);color:#6ee7b7;border:1px solid rgba(167,139,250,.3)}
.ref-link{display:flex;align-items:center;gap:8px;margin-top:18px;padding:8px 8px 8px 16px;border-radius:16px;background:rgba(8,11,18,.6);border:1px dashed var(--line-2)}
.ref-link code{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-family:var(--mono);font-weight:700;font-size:.86rem;color:#f3e8ff}
.ref-stats{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.ref-stat{display:flex;align-items:center;gap:14px}
.ref-stat .n{font-size:1.6rem;font-weight:800;line-height:1}.ref-stat .l{font-size:.72rem;color:var(--muted);margin-top:4px}
.ref-steps{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
@media(max-width:640px){.ref-steps{grid-template-columns:minmax(0,1fr)}}
.ref-step{padding:16px;border-radius:18px;background:rgba(255,255,255,.03);border:1px solid var(--line)}
.ref-step .no{width:30px;height:30px;border-radius:10px;display:grid;place-items:center;font-weight:800;font-size:.85rem;color:#1e1033;background:var(--grad);margin-bottom:10px}
.ref-step b{display:block;font-size:.9rem;margin-bottom:3px}.ref-step span{font-size:.76rem;color:var(--muted)}

/* ---- v4 additions ---- */
.belldot{position:absolute;top:-4px;right:-4px;min-width:19px;height:19px;padding:0 5px;border-radius:999px;font-size:.62rem;font-weight:800;display:grid;place-items:center;color:#fff;background:linear-gradient(135deg,#fb7185,#e11d48);box-shadow:0 0 14px rgba(244,63,94,.6);border:2px solid var(--bg)}
.bell-head{display:flex;justify-content:space-between;align-items:center;padding:8px 10px 10px;font-weight:700;font-size:.86rem}
.bell-list{max-height:min(60vh,380px);overflow-y:auto;display:flex;flex-direction:column;gap:4px}
.nt{display:flex;gap:11px;padding:10px;border-radius:14px;font-size:.8rem;line-height:1.45}
.nt.un{background:rgba(139,92,246,.12)}
.nt i{width:30px;height:30px;border-radius:10px;display:grid;place-items:center;flex:none;font-size:.8rem;background:rgba(255,255,255,.06);color:var(--sky)}
.nt.success i{color:#86efac;background:var(--ok-bg)}.nt.error i{color:#fda4af;background:rgba(251,113,133,.12)}
.nt .d{font-size:.66rem;color:var(--faint);margin-top:2px}
.lockbox{position:relative;overflow:hidden;text-align:center;padding:38px 22px;border-radius:28px;background:radial-gradient(90% 120% at 50% 0%,rgba(217,70,239,.22),rgba(244,63,94,.12) 55%,rgba(11,15,23,.9));border:1px solid var(--line-2);box-shadow:0 24px 70px rgba(139,92,246,.2)}
.lockbox .lk{width:64px;height:64px;border-radius:22px;margin:0 auto 14px;display:grid;place-items:center;font-size:1.6rem;color:#1e1033;background:var(--grad);box-shadow:0 0 50px rgba(139,92,246,.55)}
.lockbox h2{font-size:1.3rem;font-weight:800}
.qact{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px;margin-top:14px}
@media(max-width:700px){.qact{grid-template-columns:repeat(2,minmax(0,1fr))}}
.qact a{display:flex;align-items:center;gap:11px;padding:13px 14px;border-radius:18px;background:rgba(255,255,255,.04);border:1px solid var(--line);font-size:.82rem;font-weight:700;transition:.25s}
.qact a:hover{border-color:var(--line-2);transform:translateY(-2px);background:rgba(139,92,246,.1)}
.qact a i{width:34px;height:34px;border-radius:11px;display:grid;place-items:center;flex:none;color:var(--ice);background:linear-gradient(145deg,rgba(217,70,239,.28),rgba(244,63,94,.18))}
.qact small{display:block;font-weight:500;color:var(--muted);font-size:.68rem}
.opt{display:flex;align-items:center;gap:14px;width:100%;text-align:left;padding:14px 16px;border-radius:18px;background:rgba(255,255,255,.04);border:1px solid var(--line);transition:.25s;margin-bottom:10px}
.opt:hover:not(.off){border-color:var(--sky);background:rgba(139,92,246,.1);transform:translateY(-1px)}
.opt.off{opacity:.55;cursor:not-allowed}
.opt .oi{width:42px;height:42px;border-radius:14px;display:grid;place-items:center;flex:none;color:var(--ice);background:linear-gradient(145deg,rgba(217,70,239,.28),rgba(244,63,94,.18))}
.opt b{display:block;font-size:.92rem}.opt span{font-size:.74rem;color:var(--muted)}
.opt .go{margin-left:auto;color:var(--faint)}
.psum{display:flex;align-items:center;gap:14px;padding:14px 16px;border-radius:18px;margin-bottom:16px;background:linear-gradient(120deg,rgba(217,70,239,.16),rgba(244,63,94,.1));border:1px solid var(--line-2)}
.psum .ic{font-size:1.8rem}.psum .pr{margin-left:auto;font-size:1.4rem;font-weight:800}
.meths{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:10px;margin-bottom:12px}
.meth{display:flex;align-items:center;justify-content:center;gap:9px;padding:.8rem .6rem;border-radius:16px;font-weight:700;font-size:.84rem;background:rgba(255,255,255,.04);border:1px solid var(--line);transition:.2s}
.meth i{width:10px;height:10px;border-radius:50%}
.meth.on{border-color:var(--sky);background:rgba(139,92,246,.16);box-shadow:0 0 24px rgba(139,92,246,.25)}
.mnum{display:flex;align-items:center;gap:10px;padding:12px 14px;border-radius:16px;margin-bottom:14px;background:rgba(8,11,18,.6);border:1px dashed var(--line-2)}
.mnum code{font-family:var(--mono);font-size:1.05rem;font-weight:700;letter-spacing:.06em;flex:1;color:var(--ice)}
.mnum small{display:block;font-size:.66rem;color:var(--muted);font-family:'Sora',sans-serif;letter-spacing:0}
.mreq{display:flex;align-items:center;gap:12px;padding:12px 2px;border-bottom:1px solid var(--line);font-size:.82rem}
.mreq:last-child{border-bottom:0}
.sec-lbl{font-size:.7rem;font-weight:700;letter-spacing:.1em;text-transform:uppercase;color:var(--faint);margin:0 0 10px}
.two-c{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media(max-width:520px){.two-c{grid-template-columns:1fr}}
.logrow{display:flex;gap:12px;align-items:center;padding:10px 0;border-bottom:1px solid var(--line);font-size:.8rem}
.logrow:last-child{border-bottom:0}.logrow i{color:var(--sky);width:18px;text-align:center}
.avatar{width:58px;height:58px;border-radius:20px;display:grid;place-items:center;font-size:1.4rem;font-weight:800;color:#1e1033;background:var(--grad);box-shadow:0 0 36px rgba(139,92,246,.45);flex:none}
</style>
</head>
<body>

<header class="topbar">
  <div class="in">
    <a href="#/" class="flex items-center gap2" style="min-width:0">
      <span class="mark"><i class="fas fa-cloud"></i></span>
      <div style="min-width:0"><div class="logo">{{ site.brand }}</div><div class="tiny muted ellipsis hide-m" id="hdrName" style="max-width:190px"></div></div>
    </a>
    <div class="flex items-center gap1">
      <a href="#/wallet" class="chip wchip" id="wChip" title="Wallet"><i class="fas fa-wallet"></i> <b id="wChipV">0.00</b></a>
      <span class="chip hide-m" id="expChip" style="display:none"></span>
      <div class="menu">
        <button class="iconbtn" id="bellBtn" onclick="openBell()" aria-label="Notifications" style="position:relative"><i class="fas fa-bell"></i><span class="belldot hide" id="bellDot">0</span></button>
        <div class="menu-panel" id="bellMenu" style="min-width:min(350px,88vw)">
          <div class="bell-head"><span><i class="fas fa-bell" style="color:var(--sky)"></i> Notifications</span><span class="tiny faint" id="bellSub"></span></div>
          <div class="bell-list" id="bellList"><div class="empty" style="padding:24px"><i class="fas fa-bell-slash"></i>No notifications</div></div>
        </div>
      </div>
      <div class="menu">
        <button class="iconbtn" onclick="FX.menu('mainMenu')" aria-label="Menu"><i class="fas fa-ellipsis-vertical"></i></button>
        <div class="menu-panel" id="mainMenu">
          <a href="#/" class="menu-item" onclick="FX.menu('mainMenu',false)"><i class="fas fa-gauge-high"></i> Dashboard</a>
          <a href="#/create" class="menu-item" onclick="FX.menu('mainMenu',false)"><i class="fas fa-circle-plus"></i> Create server</a>
          <a href="#/wallet" class="menu-item" onclick="FX.menu('mainMenu',false)"><i class="fas fa-wallet"></i> Wallet</a>
          <a href="#/refer" class="menu-item" onclick="FX.menu('mainMenu',false)"><i class="fas fa-user-plus"></i> Refer &amp; Earn</a>
          <a href="#/plans" class="menu-item" onclick="FX.menu('mainMenu',false)"><i class="fas fa-crown"></i> Plans</a>
          <a href="#/account" class="menu-item" onclick="FX.menu('mainMenu',false)"><i class="fas fa-id-badge"></i> My account</a>
          {% if site.links.support %}<a href="{{ site.links.support }}" target="_blank" rel="noopener" class="menu-item"><i class="fab fa-telegram"></i> Support</a>{% endif %}
          <div class="sep" style="margin:6px 4px"></div>
          <a href="/logout" class="menu-item danger"><i class="fas fa-right-from-bracket"></i> Logout</a>
        </div>
      </div>
    </div>
  </div>
</header>

<main class="container">

<!-- ================= DASHBOARD ================= -->
<section id="pg-home" class="page">
  {% if site.announcement %}<div class="banner"><i class="fas fa-bullhorn"></i><span>{{ site.announcement }}</span></div>{% endif %}

  <div class="lockbox mt2 hide" id="lockBox">
    <div class="lk"><i class="fas fa-rocket"></i></div>
    <h2>Welcome, <span class="gtext" id="lkName"></span>!</h2>
    <p class="muted small mt1" style="max-width:480px;margin-left:auto;margin-right:auto">You don't have an active plan yet. Add money to your wallet and pick a plan — your servers unlock instantly.</p>
    <div class="flex gap2 justify-center wrap mt3">
      <a href="#/plans" class="btn btn-primary" style="padding:.85rem 1.4rem"><i class="fas fa-crown"></i> Choose a plan</a>
      <a href="#/wallet" class="btn" style="padding:.85rem 1.4rem"><i class="fas fa-wallet"></i> Add money</a>
    </div>
  </div>
  <div class="alert warn mt2 hide" id="renewBox"><i class="fas fa-hourglass-half"></i><span id="renewTxt" class="grow"></span><a href="#/plans" class="btn btn-sm btn-warn">Renew now</a></div>

  <div class="qact">
    <a href="#/create" id="qCreate"><i class="fas fa-circle-plus"></i><div>Create server<small>Deploy a new bot</small></div></a>
    <a href="#/wallet"><i class="fas fa-wallet"></i><div>Add money<small id="qBal">Wallet</small></div></a>
    <a href="#/plans"><i class="fas fa-crown"></i><div>Plans<small>Buy or renew</small></div></a>
    <a href="#/refer"><i class="fas fa-user-plus"></i><div>Refer &amp; earn<small>Get wallet bonus</small></div></a>
  </div>

  <div id="homeBody">
  <div class="card mt2">
    <div class="flex justify-between items-center wrap gap2 mb2">
      <div class="flex gap1 wrap">
        <span class="chip"><i class="fas fa-crown"></i> <b id="planName"></b></span>
        <span class="chip"><i class="fas fa-gauge-high"></i> CPU <b id="cpuLimChip"></b></span>
        <span class="chip" id="expChip2"></span>
      </div>
      <button class="btn btn-sm btn-danger" onclick="stopAll()"><i class="fas fa-power-off"></i> Stop all</button>
    </div>
    <div class="res-grid">
      <div class="res"><div class="top"><span>Servers</span><i class="fas fa-server"></i></div><div class="val" id="rSrv">0</div><div class="of" id="rSrvOf"></div><div class="bar"><i id="bSrv" style="width:0"></i></div></div>
      <div class="res"><div class="top"><span>RAM</span><i class="fas fa-memory"></i></div><div class="val" id="rRam">0 MB</div><div class="of" id="rRamOf"></div><div class="bar"><i id="bRam" style="width:0"></i></div></div>
      <div class="res"><div class="top"><span>Disk</span><i class="fas fa-hard-drive"></i></div><div class="val" id="rDisk">0 MB</div><div class="of" id="rDiskOf"></div><div class="bar"><i id="bDisk" style="width:0"></i></div></div>
      <div class="res"><div class="top"><span>CPU now</span><i class="fas fa-microchip"></i></div><div class="val" id="rCpu">0%</div><div class="of" id="rCpuOf"></div><div class="bar"><i id="bCpu" style="width:0"></i></div></div>
    </div>
  </div>

  <div class="page-head mt3">
    <h2><i class="fas fa-layer-group"></i> My servers <span class="chip" style="font-size:.7rem;padding:.2rem .6rem" id="srvCount"></span></h2>
    <a href="#/create" class="btn btn-primary btn-sm"><i class="fas fa-plus"></i> Create server</a>
  </div>
  <div class="srv-list" id="srvList"></div>
  </div>
</section>

<!-- ================= CREATE ================= -->
<section id="pg-create" class="page hide">
  <a href="#/" class="back"><i class="fas fa-arrow-left"></i> Back to dashboard</a>
  <div class="card" style="max-width:640px;margin:0 auto">
    <div class="card-title mb2" style="font-size:1.1rem"><i class="fas fa-circle-plus"></i> Create server</div>
    <div class="label">LANGUAGE</div>
    <div class="langs mb2" id="langs">
      <div class="lang on" data-l="python" data-f="main.py"><i class="fab fa-python"></i>Python</div>
      <div class="lang" data-l="node" data-f="index.js"><i class="fab fa-node-js"></i>Node.js</div>
      <div class="lang" data-l="shell" data-f="start.sh"><i class="fas fa-terminal"></i>Shell</div>
    </div>
    <div class="field"><label>SERVER NAME</label><input class="input" id="cName" maxlength="40" placeholder="e.g. My Telegram Bot"></div>
    <div class="field"><label>MAIN FILE <span class="faint">(the file that starts your server)</span></label><input class="input mono" id="cMain" value="main.py" spellcheck="false"></div>
    <div class="field"><label>UPLOAD YOUR FILES <span class="faint">(optional — you can also do it later)</span></label>
      <input type="file" id="cFiles" multiple class="input" style="padding:.6rem">
    </div>
    <div class="alert info" style="margin-bottom:16px"><i class="fas fa-circle-info"></i><span id="cLimit"></span></div>
    <button class="btn btn-primary btn-block" id="cBtn" onclick="createServer()" style="padding:.9rem"><i class="fas fa-rocket"></i> Create server</button>
  </div>
</section>

<!-- ================= MANAGE SERVER ================= -->
<section id="pg-server" class="page hide">
  <a href="#/" class="back"><i class="fas fa-arrow-left"></i> All servers</a>
  <div class="card">
    <div class="srv-top mb2">
      <div class="mark" style="width:52px;height:52px;border-radius:17px;font-size:1.3rem" id="sIco"><i class="fab fa-python"></i></div>
      <div class="grow"><div class="srv-name ellipsis" id="sName" style="font-size:1.15rem"></div><div class="tiny muted mono ellipsis" id="sMain"></div></div>
      <span id="sBadge"></span>
    </div>
    <div class="srv-btns three">
      <button class="btn btn-ok" id="bStart" onclick="act('run')"><i class="fas fa-play"></i> Start</button>
      <button class="btn btn-danger" id="bStop" onclick="act('stop')"><i class="fas fa-stop"></i> Stop</button>
      <button class="btn btn-warn" id="bRestart" onclick="act('restart')"><i class="fas fa-rotate"></i> Restart</button>
    </div>
    <div class="setting-row" style="margin-top:12px;border-bottom:0;padding-bottom:0">
      <div><div class="bold small"><i class="fas fa-arrows-rotate" style="color:var(--sky)"></i> Auto restart</div><div class="tiny faint">Restart automatically if the server crashes</div></div>
      <label class="switch"><input type="checkbox" id="sAuto"><span></span></label>
    </div>
    <div class="metrics mt2" id="sMetrics"></div>
  </div>

  <nav class="tabs stabs" id="stabs">
    <button data-t="console" class="on"><i class="fas fa-terminal"></i>Console</button>
    <button data-t="files"><i class="fas fa-folder-open"></i>Files</button>
    <button data-t="github"><i class="fab fa-github"></i>GitHub</button>
    <button data-t="settings"><i class="fas fa-gear"></i>Settings</button>
  </nav>

  <div id="st-console" class="mt2">
    <div class="card">
      <div class="flex justify-between items-center mb2"><div class="card-title"><i class="fas fa-terminal"></i> Live console</div><div class="flex gap2"><button class="btn btn-xs" onclick="viewInstallLog()"><i class="fas fa-box-open"></i> View Log</button><button class="btn btn-xs" onclick="clearConsole()"><i class="fas fa-eraser"></i> Clear</button></div></div>
      <div class="console" id="logs"></div>
      <div class="flex gap2 mt2">
        <div class="grow input-ico"><i class="fas fa-dollar-sign"></i><input class="input mono" id="cmdInput" placeholder="Command, e.g. pip install requests" autocomplete="off" spellcheck="false"></div>
        <button class="btn btn-primary" onclick="sendCmd()" aria-label="Send"><i class="fas fa-paper-plane"></i></button>
      </div>
    </div>
  </div>

  <div id="st-files" class="mt2 hide">
    <div class="card dropzone" id="dropzone">
      <div class="flex justify-between items-center wrap gap2 mb2">
        <div class="crumbs" id="crumbs"></div>
        <div class="flex gap1 wrap" id="fileToolbarNormal">
          <input type="file" id="fileInput" multiple class="hide">
          <button class="btn btn-sm btn-primary" onclick="fileInput.click()"><i class="fas fa-upload"></i> Upload</button>
          <button class="btn btn-sm" onclick="newFolder()"><i class="fas fa-folder-plus"></i> Folder</button>
          <button class="btn btn-sm" onclick="newFile()"><i class="fas fa-file-circle-plus"></i> File</button>
          <button class="btn btn-sm" onclick="toggleSelectMode(true)"><i class="fas fa-square-check"></i> Select</button>
        </div>
        <div class="flex gap1 wrap items-center hide" id="fileToolbarSelect">
          <label class="flex items-center gap1" style="cursor:pointer"><input type="checkbox" id="selAllChk"> <span class="tiny">Select all</span></label>
          <span class="tiny faint" id="selCount">0 selected</span>
          <button class="btn btn-sm" id="btnDlSel" disabled onclick="downloadSelected()"><i class="fas fa-download" style="color:#e879f9"></i> Download selected</button>
          <button class="btn btn-sm" style="border-color:rgba(251,113,133,.4)" id="btnDelSel" disabled onclick="deleteSelected()"><i class="fas fa-trash" style="color:#fb7185"></i> Delete selected</button>
          <button class="btn btn-sm" onclick="toggleSelectMode(false)"><i class="fas fa-xmark"></i> Cancel</button>
        </div>
      </div>
      <div id="fileList"></div>
      <p class="tiny faint mt2"><i class="fas fa-circle-info"></i> Tap a file for options. Drag &amp; drop to upload (max 50 MB per upload). ZIP files can be extracted.</p>
    </div>
  </div>

  <div id="st-github" class="mt2 hide">
    <div class="grid cols-2">
      <div class="card">
        <div class="card-title mb2"><i class="fab fa-github"></i> Deploy from GitHub</div>
        <div class="field"><label>REPOSITORY URL</label><input class="input mono" id="ghUrl" placeholder="https://github.com/user/repo" spellcheck="false"></div>
        <div class="field"><label>ACCESS TOKEN <span class="faint">(private repos only)</span></label><input class="input mono" id="ghToken" type="password" placeholder="ghp_xxxxxxxx" autocomplete="off"></div>
        <button class="btn btn-primary btn-block" onclick="deploy()"><i class="fas fa-cloud-arrow-down"></i> Deploy</button>
      </div>
      <div class="card">
        <div class="flex justify-between items-center mb2"><div class="card-title"><i class="fas fa-terminal"></i> Deployment log</div><button class="btn btn-xs" onclick="clearGit()"><i class="fas fa-eraser"></i> Clear</button></div>
        <div class="console mini" id="gitLogs" style="height:220px">Ready for deployment...</div>
      </div>
    </div>
  </div>

  <div id="st-settings" class="mt2 hide">
    <div class="grid cols-2">
      <div class="card">
        <div class="card-title mb2"><i class="fas fa-sliders"></i> Server settings</div>
        <div class="field"><label>SERVER NAME</label><input class="input" id="eName" maxlength="40"></div>
        <div class="field"><label>MAIN FILE</label><input class="input mono" id="eMain" list="mainList" spellcheck="false"><datalist id="mainList"></datalist></div>
        <div class="field"><label>REQUIREMENTS FILE</label><input class="input mono" id="eReq" placeholder="requirements.txt" spellcheck="false"></div>
        <div class="setting-row"><div><div class="bold small">Auto-install requirements</div><div class="tiny faint">pip install before every start</div></div><label class="switch"><input type="checkbox" id="eInstall"><span></span></label></div>
        <button class="btn btn-primary mt2" onclick="saveServer()"><i class="fas fa-floppy-disk"></i> Save settings</button>
      </div>
      <div class="card" style="align-self:start">
        <div class="card-title mb2" style="color:var(--bad)"><i class="fas fa-triangle-exclamation" style="color:var(--bad)"></i> Danger zone</div>
        <p class="small muted mb2">Deleting a server removes all of its files and logs permanently.</p>
        <button class="btn btn-danger" onclick="deleteServer()"><i class="fas fa-trash"></i> Delete this server</button>
      </div>
    </div>
  </div>
</section>

<!-- ================= WALLET ================= -->
<section id="pg-wallet" class="page hide">
  <a href="#/" class="back"><i class="fas fa-arrow-left"></i> Back to dashboard</a>
  <div class="wallet-hero" id="wHero">
    <div class="wh-top"><span><i class="fas fa-wallet"></i>Wallet balance</span><span class="wh-chip"></span></div>
    <div class="wh-amt"><span class="cur" id="wCur">৳</span><span id="wBal">0.00</span></div>
    <div class="wh-sub">Use your balance to buy or renew plans instantly.</div>
    <div class="wh-actions">
      <button class="btn btn-primary" onclick="focusAdd()"><i class="fas fa-plus"></i> Add money</button>
      <button class="btn" onclick="focusRedeem()"><i class="fas fa-gift"></i> Redeem code</button>
      <a class="btn" href="#/refer"><i class="fas fa-user-plus"></i> Refer &amp; Earn</a>
    </div>
  </div>

  <div class="wgrid mt3" id="wgrid">
    <div class="card" id="addCard">
      <div class="wcard-h"><div class="ico"><i class="fas fa-circle-plus"></i></div><div><b>Add money</b><span id="addHint">Secure online payment</span></div></div>
      <div class="qa" id="qa"></div>
      <div class="amt-in mb2"><span class="sym" id="addSym">৳</span><input class="input" id="addAmt" type="number" inputmode="decimal" min="1" step="0.01" placeholder="Enter amount"></div>
      <button class="btn btn-primary btn-block" id="addBtn" onclick="topup()"><i class="fas fa-lock"></i> Continue to payment</button>
      <p class="tiny faint mt2" id="addNote"></p>
    </div>
    <div class="card" id="rdmCard">
      <div class="wcard-h"><div class="ico"><i class="fas fa-gift"></i></div><div><b>Redeem code</b><span>Have a gift or promo code? Add it here.</span></div></div>
      <input class="input rdm-in mb2" id="rdmIn" placeholder="RDM-XXXX-XXXX" maxlength="20" autocomplete="off" autocapitalize="characters" spellcheck="false">
      <button class="btn btn-ok btn-block" id="rdmBtn" onclick="redeem()"><i class="fas fa-ticket"></i> Redeem now</button>
      <p class="tiny faint mt2">Each code can be used once per account. Credit is added to your wallet instantly.</p>
    </div>
  </div>

  <div class="card mt3" id="manCard">
    <div class="wcard-h"><div class="ico"><i class="fas fa-hand-holding-dollar"></i></div><div><b>Manual payment</b><span>bKash · Nagad · Rocket — approved by admin</span></div></div>
    <div id="manPrev" class="meths"></div>
    <button class="btn btn-primary" id="manBtn" onclick="openManual({kind:'topup'})"><i class="fas fa-paper-plane"></i> Add money manually</button>
    <div class="sec-lbl mt3">My payment requests</div>
    <div id="manList"><div class="empty" style="padding:18px"><i class="fas fa-inbox"></i>No requests yet.</div></div>
  </div>

  <div class="card mt3">
    <div class="page-head" style="margin-bottom:6px"><h2><i class="fas fa-clock-rotate-left"></i> Transactions</h2></div>
    <div id="txList"><div class="empty" style="padding:26px"><i class="fas fa-receipt"></i>No transactions yet.</div></div>
  </div>
</section>

<!-- ================= REFER & EARN ================= -->
<section id="pg-refer" class="page hide">
  <a href="#/" class="back"><i class="fas fa-arrow-left"></i> Back to dashboard</a>
  <div class="ref-hero">
    <span class="ref-badge"><i class="fas fa-gift"></i> Refer &amp; Earn</span>
    <h2>Earn <b id="rwTxt">৳2</b> for every friend you refer</h2>
    <div class="wh-sub">Share your link. When a friend starts a new panel through it, the bonus lands in your wallet instantly.</div>
    <div class="ref-link"><code id="rfLink">Loading…</code><button class="btn btn-sm" onclick="copyRef()"><i class="fas fa-copy"></i> Copy</button></div>
    <div class="wh-actions"><button class="btn btn-primary" onclick="shareRef()"><i class="fas fa-share-nodes"></i> Share link</button><a class="btn" href="#/wallet"><i class="fas fa-wallet"></i> My wallet</a></div>
  </div>
  <div class="ref-stats mt3">
    <div class="card"><div class="ref-stat"><div class="wcard-h" style="margin:0"><div class="ico"><i class="fas fa-user-group"></i></div></div><div><div class="n" id="rfCount">0</div><div class="l">Friends referred</div></div></div></div>
    <div class="card"><div class="ref-stat"><div class="wcard-h" style="margin:0"><div class="ico"><i class="fas fa-coins"></i></div></div><div><div class="n" id="rfEarned">৳0</div><div class="l">Total earned</div></div></div></div>
  </div>
  <div class="card mt3">
    <div class="page-head" style="margin-bottom:12px"><h2><i class="fas fa-route"></i> How it works</h2></div>
    <div class="ref-steps">
      <div class="ref-step"><div class="no">1</div><b>Copy your link</b><span>Your personal link is above.</span></div>
      <div class="ref-step"><div class="no">2</div><b>Friend joins</b><span>They open it and start a new panel.</span></div>
      <div class="ref-step"><div class="no">3</div><b>You get paid</b><span id="rfStep3">Bonus is added to your wallet.</span></div>
    </div>
  </div>
  <div class="card mt3">
    <div class="page-head" style="margin-bottom:6px"><h2><i class="fas fa-clock-rotate-left"></i> Recent referrals</h2></div>
    <div id="rfList"><div class="empty" style="padding:26px"><i class="fas fa-user-plus"></i>No referrals yet. Share your link to start earning.</div></div>
  </div>
</section>

<!-- ================= PLANS ================= -->
<section id="pg-plans" class="page hide">
  <a href="#/" class="back"><i class="fas fa-arrow-left"></i> Back to dashboard</a>
  <div class="page-head"><h2><i class="fas fa-crown"></i> Plans</h2><span class="chip">Current: <b id="curPlan"></b></span></div>
  <div class="grid cols-3 plans-grid" style="align-items:stretch">
    {% for p in site.plans %}
    <div class="card plan-card {% if p.featured %}hot{% endif %}" data-plan="{{ p.name }}">
      {% if p.featured %}<div class="ribbon">MOST POPULAR</div>{% endif %}
      <div class="plan-ic">{{ p.icon }}</div>
      <h3 class="plan-name">{{ p.name }}</h3>
      <div class="small muted">{{ p.sub }}</div>
      <div class="plan-amt gtext">{{ p.price }}</div>
      <ul class="plan-ul">{% for f in p.features %}<li><i class="fas fa-check"></i>{{ f }}</li>{% endfor %}</ul>
      {% if (p.amount and p.amount > 0) or p.free %}
      <button class="btn {% if p.featured %}btn-primary{% endif %} btn-block" onclick="choosePlan('{{ p.name|e }}')"><i class="fas fa-bolt"></i> {{ p.cta or 'Buy Now' }}</button>
      {% else %}
        {% set buy = p.link or site.links.support or site.links.bot %}
        {% if buy %}<a class="btn {% if p.featured %}btn-primary{% endif %} btn-block" href="{{ buy }}" target="_blank" rel="noopener"><i class="fas fa-cart-shopping"></i> {{ p.cta or 'Buy Now' }}</a>
        {% else %}<button class="btn btn-block" disabled>Contact support</button>{% endif %}
      {% endif %}
    </div>
    {% endfor %}
  </div>
  <p class="tiny faint center mt3">Pay from your wallet, online, or manually with bKash / Nagad / Rocket. Your plan activates right after payment.</p>
</section>

<!-- ================= ACCOUNT ================= -->
<section id="pg-account" class="page hide">
  <a href="#/" class="back"><i class="fas fa-arrow-left"></i> Back to dashboard</a>
  <div class="card" style="max-width:560px;margin:0 auto">
    <div class="card-title mb2" style="font-size:1.1rem"><i class="fas fa-id-badge"></i> My account</div>
    <div class="label">REGISTRATION CODE</div>
    <div class="flex gap1 mb2">
      <div class="input mono grow" id="codeBox" style="letter-spacing:.1em;font-weight:600;overflow:hidden">FLEXX-••••-••••</div>
      <button class="btn btn-sm" id="codeEye" onclick="toggleCode()"><i class="fas fa-eye"></i></button>
      <button class="btn btn-sm" onclick="FX.copy(P.code,'Code copied!')"><i class="fas fa-copy"></i></button>
    </div>
    <table class="tbl small" id="infoTbl"></table>
    {% if site.links.support %}<a href="{{ site.links.support }}" target="_blank" rel="noopener" class="btn btn-block mt2"><i class="fab fa-telegram"></i> Telegram support</a>{% endif %}
    <a href="/logout" class="btn btn-block mt1"><i class="fas fa-right-from-bracket"></i> Logout</a>
  </div>

  <div class="card mt3" style="max-width:560px;margin-left:auto;margin-right:auto">
    <div class="card-title mb2"><i class="fas fa-user-pen"></i> Profile</div>
    <div class="flex gap2 items-center mb2"><div class="avatar" id="acAv">U</div><div class="grow" style="min-width:0"><div class="bold ellipsis" id="acEmail">—</div><div class="tiny muted" id="acSince"></div></div></div>
    <div class="field"><label>DISPLAY NAME</label><input class="input" id="acName" maxlength="40"></div>
    <button class="btn btn-primary" onclick="saveProfile()"><i class="fas fa-floppy-disk"></i> Save profile</button>
  </div>

  <div class="card mt3" style="max-width:560px;margin-left:auto;margin-right:auto">
    <div class="card-title mb2"><i class="fas fa-shield-halved"></i> Security</div>
    <div class="field hide" id="acEmailF"><label>EMAIL FOR LOGIN</label><input class="input" id="acEmailIn" type="email" placeholder="you@example.com"></div>
    <div class="field" id="acCurF"><label>CURRENT PASSWORD</label><input class="input" id="acCur" type="password" autocomplete="current-password"></div>
    <div class="field"><label id="acNewL">NEW PASSWORD</label><input class="input" id="acNew" type="password" autocomplete="new-password" placeholder="At least 6 characters"></div>
    <button class="btn btn-primary" onclick="savePassword()"><i class="fas fa-key"></i> <span id="acPwBtn">Change password</span></button>
  </div>

  <div class="card mt3" style="max-width:560px;margin-left:auto;margin-right:auto">
    <div class="card-title mb2"><i class="fas fa-clock-rotate-left"></i> Recent logins</div>
    <div id="acLog"><div class="empty" style="padding:18px">Loading…</div></div>
  </div>
</section>

</main>

<script>
const P = {{ panel|tojson }}, PLANS = {{ site.plans|tojson }}, LOCKED = P.state !== 'active';
const $ = id => document.getElementById(id);
let ST = null, curId = null, curTab = 'console', folder = '', logOff = 0, logBusy = false, codeShown = false, lang = 'python';

/* ---------- static info ---------- */
$('hdrName').textContent = P.name; $('lkName').textContent = (P.name || '').split(' ')[0] || 'there';
$('planName').textContent = P.plan || 'Custom';
$('cpuLimChip').textContent = P.cpu_limit ? P.cpu_limit + '%' : 'Unlimited';
function renderExpiry(d){
  if (LOCKED) { const n = '<i class="fas fa-circle-info"></i> <b>No active plan</b>'; $('expChip2').innerHTML = n; const c0 = $('expChip'); c0.innerHTML = n; c0.style.display = ''; return; }
  const h = (d === null || d === undefined) ? '<i class="fas fa-infinity"></i> <b>Lifetime</b>' : '<i class="fas fa-hourglass-half"></i> <b>' + d + ' day' + (d === 1 ? '' : 's') + '</b> left';
  $('expChip2').innerHTML = h; const c = $('expChip'); c.innerHTML = h; c.style.display = '';
}
renderExpiry(P.days_left);
$('infoTbl').innerHTML = [['Name', P.name], ['Plan', P.plan || 'Custom'], ['Servers allowed', P.max_files], ['RAM', FX.mb(P.ram_mb)], ['Disk', FX.mb(P.disk_mb)],
  ['CPU limit', P.cpu_limit ? P.cpu_limit + '%' : 'Unlimited'], ['Expires', P.expiry ? P.expiry.replace('T', ' ') : 'Never']]
  .map(r => '<tr><td class="muted">' + r[0] + '</td><td class="right bold">' + FX.esc(r[1]) + '</td></tr>').join('');
function toggleCode(){ codeShown = !codeShown; $('codeBox').textContent = codeShown ? P.code : 'FLEXX-••••-••••'; $('codeEye').innerHTML = '<i class="fas fa-eye' + (codeShown ? '-slash' : '') + '"></i>'; }

/* ---------- plan purchase ---------- */
async function buyPlan(planName, btn, useWallet){
  const oldHtml = btn ? btn.innerHTML : '';
  if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Please wait...'; }
  const j = await FX.api('/api/buy_plan', {body:{plan: planName, wallet: !!useWallet}});
  if (j.status === 'success' && j.payment_url) { location.href = j.payment_url; return; }
  if (j.status === 'success' && j.free) { FX.toast(j.msg || 'Plan activated', 'success'); setTimeout(() => location.reload(), 900); return; }
  if (j.reason === 'insufficient_balance') {
    FX.toast(j.msg || 'Insufficient wallet balance. Please add money to your wallet to purchase this plan.', 'warning', 5000);
    setTimeout(() => { location.hash = '#/wallet'; }, 700);
  } else {
    FX.toast(j.msg || 'Could not start checkout', 'error');
  }
  if (btn) { btn.disabled = false; btn.innerHTML = useWallet ? oldHtml : '<i class="fas fa-bolt"></i> Buy Now'; }
}

/* ---------- wallet ---------- */
let W = {balance: P.wallet || 0, currency: '৳', min_add: 10, max_add: 10000, gateway: true, history: []}, wShown = 0, wLoaded = false;
const fmtMoney = v => (Math.round((+v || 0) * 100) / 100).toFixed(2);
function paintBalance(animate){
  const to = +W.balance || 0, el = $('wBal');
  $('wChipV').textContent = W.currency + fmtMoney(to); $('wCur').textContent = W.currency; $('addSym').textContent = W.currency;
  if (!animate) { el.textContent = fmtMoney(to); wShown = to; }
  else { const from = wShown, t0 = performance.now(); const step = t => { const k = Math.min(1, (t - t0) / 700), e = 1 - Math.pow(1 - k, 3); el.textContent = fmtMoney(from + (to - from) * e); if (k < 1) requestAnimationFrame(step); else wShown = to; }; requestAnimationFrame(step); }
  document.querySelectorAll('.wallet-pay').forEach(b => { b.style.display = to >= +b.dataset.amt ? '' : 'none'; });
}
const TXI = {referral:'fa-user-plus', topup:'fa-arrow-down', redeem:'fa-gift', purchase:'fa-cart-shopping', admin:'fa-user-shield'};
function renderTx(){
  const l = W.history || [];
  $('txList').innerHTML = l.length ? l.map(t => {
    const pos = t.amount >= 0;
    return '<div class="tx"><div class="ti ' + (pos ? 'in' : 'out') + '"><i class="fas ' + (TXI[t.kind] || 'fa-wallet') + '"></i></div>' +
      '<div style="min-width:0"><div class="tn">' + FX.esc(t.note || t.kind) + '</div><div class="td">' + FX.esc((t.t || '').replace('T', ' ').slice(0, 16)) + '</div></div>' +
      '<div class="ta ' + (pos ? 'pos' : 'neg') + '">' + (pos ? '+' : '−') + W.currency + fmtMoney(Math.abs(t.amount)) + '<small>Bal ' + W.currency + fmtMoney(t.balance) + '</small></div></div>';
  }).join('') : '<div class="empty" style="padding:26px"><i class="fas fa-receipt"></i>No transactions yet.</div>';
}
function renderQuick(){
  const base = [50, 100, 200, 500].filter(v => v >= W.min_add && v <= W.max_add);
  const list = base.length ? base : [W.min_add];
  $('qa').innerHTML = list.map(v => '<button type="button" data-v="' + v + '">' + W.currency + v + '</button>').join('');
  $('qa').style.gridTemplateColumns = 'repeat(' + Math.min(4, list.length) + ',minmax(0,1fr))';
  $('addAmt').min = W.min_add; $('addAmt').max = W.max_add;
  $('addNote').textContent = 'Minimum ' + W.currency + W.min_add + ' · Maximum ' + W.currency + W.max_add + '.';
  $('addHint').textContent = W.gateway ? 'Secure online payment' : 'Online payment unavailable – use a redeem code';
  $('addBtn').disabled = !W.gateway;
}
$('qa').addEventListener('click', e => { const b = e.target.closest('button[data-v]'); if (!b) return; $('addAmt').value = b.dataset.v; syncQuick(); });
$('addAmt').addEventListener('input', syncQuick);
function syncQuick(){ document.querySelectorAll('#qa button').forEach(b => b.classList.toggle('on', +b.dataset.v === +$('addAmt').value)); }
async function loadWallet(animate){
  const j = await FX.api('/api/wallet', {quiet:true});
  if (j.status !== 'success') return;
  W = {balance: j.balance, currency: j.currency, min_add: j.min_add, max_add: j.max_add, gateway: j.gateway, history: j.history}; wLoaded = true;
  paintBalance(animate); renderQuick(); renderTx();
}
function focusAdd(){ $('addCard').scrollIntoView({behavior:'smooth', block:'center'}); setTimeout(() => $('addAmt').focus({preventScroll:true}), 350); }
function focusRedeem(){ $('rdmCard').scrollIntoView({behavior:'smooth', block:'center'}); setTimeout(() => $('rdmIn').focus({preventScroll:true}), 350); }
async function topup(){
  const amt = parseFloat($('addAmt').value);
  if (!(amt >= W.min_add && amt <= W.max_add)) return FX.toast('Enter an amount between ' + W.currency + W.min_add + ' and ' + W.currency + W.max_add, 'warning');
  const b = $('addBtn'); b.disabled = true; b.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Redirecting...';
  const j = await FX.api('/api/wallet/topup', {body:{amount: amt}});
  if (j.status === 'success' && j.payment_url) { location.href = j.payment_url; return; }
  FX.toast(j.msg || 'Could not start payment', 'error');
  b.disabled = false; b.innerHTML = '<i class="fas fa-lock"></i> Continue to payment';
}
async function redeem(){
  const code = $('rdmIn').value.trim();
  if (!code) return FX.toast('Enter your redeem code', 'warning');
  const b = $('rdmBtn'); b.disabled = true; b.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Checking...';
  const j = await FX.api('/api/wallet/redeem', {body:{code}});
  b.disabled = false; b.innerHTML = '<i class="fas fa-ticket"></i> Redeem now';
  if (j.status !== 'success') return FX.toast(j.msg || 'Could not redeem', 'error');
  $('rdmIn').value = ''; FX.toast(j.msg, 'success', 3500);
  const h = $('wHero'); h.classList.remove('pulse'); void h.offsetWidth; h.classList.add('pulse');
  await loadWallet(true);
}
$('rdmIn').addEventListener('keydown', e => { if (e.key === 'Enter') redeem(); });
paintBalance(false);

/* ---------- referral ---------- */
let RF = null;
async function loadRef(){
  const j = await FX.api('/api/referral', {quiet:true}); if (j.status !== 'success') return;
  RF = j; const c = j.currency || '৳';
  $('rfLink').textContent = j.link; $('rwTxt').textContent = c + fmtMoney(j.reward).replace(/\.00$/, '');
  $('rfCount').textContent = j.count; $('rfEarned').textContent = c + fmtMoney(j.earned).replace(/\.00$/, '');
  $('rfStep3').textContent = j.enabled ? c + fmtMoney(j.reward).replace(/\.00$/, '') + ' is added to your wallet per friend.' : 'Referral rewards are currently paused.';
  $('rfList').innerHTML = j.log.length ? j.log.map(t => '<div class="tx"><div class="ti in"><i class="fas fa-user-plus"></i></div><div style="min-width:0"><div class="tn">' + FX.esc(t.who || 'New user') + '</div><div class="td">' + FX.esc((t.t || '').replace('T', ' ').slice(0, 16)) + '</div></div><div class="ta pos">+' + c + fmtMoney(t.amount).replace(/\.00$/, '') + '</div></div>').join('') : '<div class="empty" style="padding:26px"><i class="fas fa-user-plus"></i>No referrals yet. Share your link to start earning.</div>';
}
function copyRef(){ if (RF) FX.copy(RF.link, 'Referral link copied'); }
async function shareRef(){
  if (!RF) return;
  const text = 'Get a hosting panel on ' + {{ site.brand|tojson }} + ': ' + RF.link;
  if (navigator.share) { try { await navigator.share({title:{{ site.brand|tojson }}, text, url:RF.link}); return; } catch (e) { if (e && e.name === 'AbortError') return; } }
  FX.copy(RF.link, 'Referral link copied');
}

/* ---------- router ---------- */
function markPlan(){
  $('curPlan').textContent = P.plan || 'Custom';
  document.querySelectorAll('.plan-card').forEach(c => c.classList.toggle('cur', (c.dataset.plan || '').toLowerCase() === (P.plan || '').toLowerCase()));
}
function route(){
  const hashRaw = location.hash.replace(/^#\/?/, ''), qi = hashRaw.indexOf('?'), hq = new URLSearchParams(qi >= 0 ? hashRaw.slice(qi + 1) : '');
  const parts = (qi >= 0 ? hashRaw.slice(0, qi) : hashRaw).split('/');
  if (LOCKED && (parts[0] === 'create' || parts[0] === 'server')) { FX.toast('Buy a plan to create and run servers.', 'warning', 4000); location.hash = '#/plans'; return; }
  ['home', 'create', 'server', 'account', 'plans', 'wallet', 'refer'].forEach(x => $('pg-' + x).classList.add('hide'));
  window.scrollTo(0, 0);
  if (parts[0] === 'create') { $('pg-create').classList.remove('hide'); prepCreate(); }
  else if (parts[0] === 'plans') { $('pg-plans').classList.remove('hide'); markPlan(); loadWallet(false); if (hq.get('buy')) { const b = hq.get('buy'); history.replaceState(null, '', '#/plans'); setTimeout(() => choosePlan(b), 250); } }
  else if (parts[0] === 'refer') { $('pg-refer').classList.remove('hide'); loadRef(); }
  else if (parts[0] === 'wallet') { $('pg-wallet').classList.remove('hide'); loadWallet(!wLoaded); loadManual(); }
  else if (parts[0] === 'account') { $('pg-account').classList.remove('hide'); loadAccount(); }
  else if (parts[0] === 'server' && parts[1]) openServer(parts[1], parts[2] || 'console');
  else { curId = null; $('pg-home').classList.remove('hide'); renderHome(); }
}
window.addEventListener('hashchange', route);

/* ---------- state helpers ---------- */
const stateInfo = {running:['b-ok live', 'Running'], starting:['b-info', 'Starting'], installing:['b-info', 'Installing'], restarting:['b-warn', 'Restarting'],
  stopped:['b-mute', 'Stopped'], finished:['b-mute', 'Finished'], crashed:['b-bad', 'Crashed'], killed:['b-warn', 'Killed']};
const reasonTxt = {cpu:'CPU limit exceeded', ram:'RAM limit exceeded', expired:'Panel expired', suspended:'Panel suspended', deleted:'Deleted', start_failed:'Main file missing', install_failed:'Requirements failed to install - check Logs'};
const langIco = {python:'fab fa-python', node:'fab fa-node-js', shell:'fas fa-terminal'};
const badge = s => { const i = stateInfo[s.state] || stateInfo.stopped; return '<span class="badge ' + i[0] + '">' + i[1] + '</span>'; };
const srvById = id => ST ? ST.servers.find(s => s.id === id) : null;
function setBar(id, pct){ const b = $(id); b.style.width = Math.min(100, Math.max(0, pct)) + '%'; b.parentElement.className = 'bar' + (pct > 90 ? ' bad' : pct > 70 ? ' warn' : ''); }
function fileIco(n){ const e = n.split('.').pop().toLowerCase(); return e === 'py' ? 'fab fa-python' : e === 'js' ? 'fab fa-node-js' : e === 'sh' ? 'fas fa-terminal' : e === 'zip' ? 'fas fa-file-zipper' : 'fas fa-file-lines'; }
function metricsHtml(s){
  return '<span><i class="fas fa-microchip"></i><b>' + s.cpu + '%</b></span><span><i class="fas fa-memory"></i><b>' + s.ram_mb + ' MB</b></span>' +
    '<span><i class="fas fa-clock"></i><b>' + (s.running ? FX.dur(s.uptime) : '—') + '</b></span>' + (s.restarts ? '<span><i class="fas fa-rotate"></i><b>' + s.restarts + '</b> restarts</span>' : '') +
    (s.state === 'killed' && s.reason ? '<span style="color:#f0abfc"><i class="fas fa-triangle-exclamation" style="color:#f0abfc"></i>' + FX.esc(reasonTxt[s.reason] || s.reason) + '</span>' : '') +
    (s.state === 'crashed' && s.reason === 'install_failed' ? '<span style="color:#fda4af"><i class="fas fa-circle-xmark" style="color:#fda4af"></i>' + FX.esc(reasonTxt.install_failed) + '</span>' :
     s.state === 'crashed' && s.exit_code !== null ? '<span style="color:#fda4af"><i class="fas fa-circle-xmark" style="color:#fda4af"></i>exit ' + s.exit_code + '</span>' : '');
}

/* ---------- home ---------- */
let homeSig = '';
function renderHome(force){
  $('lockBox').classList.toggle('hide', !LOCKED); $('homeBody').classList.toggle('hide', LOCKED); $('qCreate').style.display = LOCKED ? 'none' : '';
  $('qBal').textContent = W.currency + fmtMoney(W.balance);
  const rb = $('renewBox'), dl = P.days_left;
  if (!LOCKED && dl !== null && dl !== undefined && dl <= 3) { rb.classList.remove('hide'); $('renewTxt').textContent = 'Your plan ends in ' + dl + ' day' + (dl === 1 ? '' : 's') + '. Renew now so your servers keep running.'; } else rb.classList.add('hide');
  if (LOCKED || !ST) return; const t = ST.totals;
  $('rSrv').textContent = t.running + ' running'; $('rSrvOf').textContent = t.servers + ' of ' + t.max_servers + ' servers'; setBar('bSrv', t.servers / t.max_servers * 100);
  $('rRam').textContent = FX.mb(t.ram_mb); $('rRamOf').textContent = 'of ' + FX.mb(t.ram_limit); setBar('bRam', t.ram_mb / t.ram_limit * 100);
  $('rDisk').textContent = FX.mb(t.disk_mb); $('rDiskOf').textContent = 'of ' + FX.mb(t.disk_limit); setBar('bDisk', t.disk_mb / t.disk_limit * 100);
  $('rCpu').textContent = t.cpu + '%'; $('rCpuOf').textContent = t.cpu_limit ? 'limit ' + t.cpu_limit + '% / server' : 'no limit'; setBar('bCpu', t.cpu_limit ? t.cpu / t.cpu_limit * 100 : Math.min(100, t.cpu));
  $('srvCount').textContent = t.servers + ' / ' + t.max_servers;
  const sig = JSON.stringify(ST.servers.map(s => [s.id, s.name, s.state, s.cpu, s.ram_mb, Math.floor(s.uptime / 5), s.restarts, s.reason, s.main_file]));
  if (sig === homeSig && !force) return; homeSig = sig;
  const box = $('srvList');
  if (!ST.servers.length) { box.innerHTML = '<div class="card empty" style="grid-column:1/-1"><i class="fas fa-server"></i>You have no servers yet.<div class="mt2"><a href="#/create" class="btn btn-primary"><i class="fas fa-plus"></i> Create your first server</a></div></div>'; return; }
  box.innerHTML = ST.servers.map(s => '<div class="srv ' + (s.running ? 'run' : '') + '">' +
    '<div class="srv-top"><div class="ico"><i class="' + (langIco[s.language] || langIco.python) + '"></i></div><div class="grow" style="min-width:0"><div class="srv-name ellipsis">' + FX.esc(s.name) + '</div><div class="tiny muted mono ellipsis">' + FX.esc(s.main_file) + '</div></div>' + badge(s) + '</div>' +
    '<div class="metrics">' + metricsHtml(s) + '</div>' +
    '<div class="srv-btns">' + (s.running ? '<button class="btn btn-danger" data-a="stop" data-id="' + s.id + '"><i class="fas fa-stop"></i> Stop</button>' : '<button class="btn btn-ok" data-a="run" data-id="' + s.id + '"><i class="fas fa-play"></i> Start</button>') +
    '<a class="btn btn-primary" href="#/server/' + s.id + '/console"><i class="fas fa-sliders"></i> Manage</a></div></div>').join('');
}
$('srvList').addEventListener('click', e => { const b = e.target.closest('button[data-a]'); if (b) doAct(b.dataset.a, b.dataset.id); });
async function stopAll(){
  if (!await FX.confirm({title:'Stop all servers?', text:'Every running server will be stopped.', ok:'Stop all', danger:true})) return;
  const j = await FX.api('/api/stop_all', {body:{}}); FX.toast('Stopped ' + (j.stopped || 0) + ' server(s)', 'warning'); refresh();
}

/* ---------- stats polling ---------- */
async function refresh(){
  if (LOCKED) return;
  const j = await FX.api('/api/stats', {quiet:true});
  if (j.status !== 'success') { if (j.state === 'expired') location.reload(); return; }
  ST = j; renderExpiry(j.days_left);
  if (curId) updateServerHead(); else if (!$('pg-home').classList.contains('hide')) renderHome();
  if (!$('pg-create').classList.contains('hide')) prepCreate(true);
}
setInterval(() => { if (!document.hidden) refresh(); }, 1500);

/* ---------- actions ---------- */
async function doAct(a, id){
  const t = FX.toast({run:'Starting', stop:'Stopping', restart:'Restarting'}[a] + ' server ...', 'info', 0);
  const j = await FX.api('/api/' + a, {body:{server:id}}); t.remove();
  FX.toast(j.status === 'success' ? (j.msg || 'Done') : j.msg, j.status === 'success' ? 'success' : 'error');
  homeSig = ''; await refresh(); setTimeout(refresh, 700);
}
const act = a => doAct(a, curId);

/* ---------- create ---------- */
function prepCreate(soft){
  if (!ST) { if (!soft) refresh(); return; }
  const t = ST.totals, left = t.max_servers - t.servers;
  $('cLimit').textContent = left > 0 ? 'You are using ' + t.servers + ' of ' + t.max_servers + ' servers. ' + left + ' left.' : 'Server limit reached (' + t.max_servers + '). Delete a server to create a new one.';
  $('cBtn').disabled = left <= 0;
}
$('langs').addEventListener('click', e => {
  const l = e.target.closest('.lang'); if (!l) return; lang = l.dataset.l;
  document.querySelectorAll('#langs .lang').forEach(x => x.classList.toggle('on', x === l)); $('cMain').value = l.dataset.f;
});
async function createServer(){
  const name = $('cName').value.trim(); if (!name) return FX.toast('Give your server a name', 'warning');
  const files = $('cFiles').files, main = $('cMain').value.trim();
  const hasMain = [...files].some(f => f.name === main);
  $('cBtn').disabled = true;
  const j = await FX.api('/api/servers', {body:{name, language:lang, main_file:main, empty:hasMain}});
  if (j.status !== 'success') { $('cBtn').disabled = false; return FX.toast(j.msg, 'error'); }
  if (files.length) {
    const u = await FX.upload(files, {server:j.server.id, folder:''}); if (u.status !== 'success') FX.toast(u.msg, 'error');
  }
  FX.toast('Server created', 'success'); $('cName').value = ''; $('cFiles').value = ''; $('cBtn').disabled = false;
  await refresh(); location.hash = '#/server/' + j.server.id + '/console';
}

/* ---------- manage server ---------- */
async function openServer(id, tab){
  if (!ST) await refresh();
  if (!srvById(id)) { FX.toast('Server not found', 'error'); location.hash = '#/'; return; }
  const changed = curId !== id; curId = id; curTab = tab;
  $('pg-server').classList.remove('hide');
  if (changed) { folder = ''; logOff = 0; $('logs').innerHTML = ''; loadSettingsFields(); }
  ['console', 'files', 'github', 'settings'].forEach(t => $('st-' + t).classList.toggle('hide', t !== tab));
  document.querySelectorAll('#stabs button').forEach(b => b.classList.toggle('on', b.dataset.t === tab));
  updateServerHead();
  if (tab === 'console') pollLogs();
  if (tab === 'files') loadFiles(folder);
  if (tab === 'github') loadGit();
  if (tab === 'settings') loadSettingsFields();
}
document.querySelectorAll('#stabs button').forEach(b => b.onclick = () => { location.hash = '#/server/' + curId + '/' + b.dataset.t; });
function updateServerHead(){
  const s = srvById(curId); if (!s) { location.hash = '#/'; return; }
  $('sName').textContent = s.name; $('sMain').textContent = s.main_file;
  $('sIco').innerHTML = '<i class="' + (langIco[s.language] || langIco.python) + '"></i>';
  $('sBadge').innerHTML = badge(s); $('sMetrics').innerHTML = metricsHtml(s);
  $('bStart').disabled = s.running; $('bStop').disabled = !s.running; $('bRestart').disabled = !s.running;
  if (document.activeElement !== $('sAuto')) $('sAuto').checked = s.auto_restart;
}
$('sAuto').addEventListener('change', async e => {
  const j = await FX.api('/api/servers/' + curId, {method:'PUT', body:{auto_restart:e.target.checked}});
  FX.toast(j.status === 'success' ? 'Auto restart ' + (e.target.checked ? 'enabled' : 'disabled') : j.msg, j.status === 'success' ? 'success' : 'error', 1800); refresh();
});
const q = (extra) => 'server=' + encodeURIComponent(curId) + (extra ? '&' + extra : '');

/* console */
function colorize(txt){
  return FX.esc(txt).replace(/^(.*(?:Traceback|Error|error|Exception|failed|Failed|limit exceeded|not found).*)$/gm, '<span class="errl">$1</span>')
    .replace(/^(\[[^\]]+\] (?:Run:|Started|Stopped|Starting|Process|Auto-restarting|Requirements).*)$/gm, '<span class="sys">$1</span>');
}
async function pollLogs(){
  if (!curId || curTab !== 'console' || logBusy || $('pg-server').classList.contains('hide')) return;
  logBusy = true; const id = curId;
  const j = await FX.api('/api/logs?' + q('offset=' + logOff), {quiet:true}); logBusy = false;
  if (id !== curId || j.status !== 'success') return;
  const box = $('logs'); if (j.reset) box.innerHTML = '';
  if (j.logs) { const near = box.scrollHeight - box.scrollTop - box.clientHeight < 80; box.insertAdjacentHTML('beforeend', colorize(j.logs)); if (near || logOff === 0) box.scrollTop = box.scrollHeight; }
  logOff = j.offset;
}
setInterval(pollLogs, 600);
async function clearConsole(){ await FX.api('/api/clear_logs', {body:{server:curId}}); $('logs').innerHTML = ''; logOff = 0; }
async function sendCmd(){
  const inp = $('cmdInput'), v = inp.value.trim(); if (!v) return; inp.value = ''; const box = $('logs');
  box.insertAdjacentHTML('beforeend', '<span class="cmd">$ ' + FX.esc(v) + '</span>\n'); box.scrollTop = box.scrollHeight;
  const j = await FX.api('/api/command', {body:{server:curId, cmd:v}});
  box.insertAdjacentHTML('beforeend', (j.status === 'success' ? FX.esc(j.output || '(no output)') : '<span class="errl">' + FX.esc(j.msg) + '</span>') + '\n'); box.scrollTop = box.scrollHeight;
}
/* View Log: what must be installed by hand + ready-to-copy commands */
async function viewInstallLog(){
  const j = await FX.api('/api/install_report?' + q());
  if (j.status !== 'success') return FX.toast(j.msg || 'Could not load', 'error');
  const st = {not_found:['Not on PyPI','#fb7185'], failed:['Install failed','#fb7185'], missing:['Missing module','#fbbf24'], pending:['Not installed','#fbbf24']};
  const row = i => '<div style="padding:.65rem .7rem;margin-bottom:.5rem;border:1px solid var(--line);border-radius:12px;background:rgba(255,255,255,.04)">' +
      '<div class="flex justify-between items-center" style="gap:.5rem"><b>' + FX.esc(i.name) + '</b>' +
      '<span class="faint" style="font-size:.7rem;color:' + st[i.status][1] + '">' + st[i.status][0] + '</span></div>' +
      '<div class="flex items-center" style="gap:.5rem;margin-top:.4rem"><code class="mono grow" style="font-size:.78rem;word-break:break-all">' + FX.esc(i.cmd) + '</code>' +
      '<button class="btn btn-xs" data-c="' + FX.esc(i.cmd) + '"><i class="fas fa-copy"></i> Copy</button></div>' +
      (i.note ? '<div class="muted" style="font-size:.72rem;margin-top:.35rem">' + FX.esc(i.note) + '</div>' : '') + '</div>';
  let body;
  if (!j.items.length) {
    body = '<div class="muted" style="padding:.4rem 0">Nothing to install manually. All packages in <b>' + FX.esc(j.requirements_file) + '</b> are installed' +
           (j.installed.length ? ' (' + j.installed.map(x => FX.esc(x.name)).join(', ') + ')' : '') + '.</div>';
  } else {
    body = '<div class="muted" style="font-size:.78rem;margin-bottom:.6rem">Copy a command, paste it in the console command box below and press send - it installs automatically.</div>' +
           (j.all_cmd ? '<button class="btn btn-primary" style="width:100%;margin-bottom:.7rem" data-c="' + FX.esc(j.all_cmd) + '"><i class="fas fa-copy"></i> Copy all commands</button>' : '') +
           j.items.map(row).join('') +
           (j.installed.length ? '<div class="faint" style="font-size:.72rem;margin-top:.4rem">Already installed: ' + j.installed.map(x => FX.esc(x.name)).join(', ') + '</div>' : '');
  }
  const m = FX.modal({title:'<i class="fas fa-box-open" style="color:#8b5cf6"></i> &nbsp;Manual install', body:'<div style="max-height:65vh;overflow:auto">' + body + '</div>'});
  m.el.addEventListener('click', e => { const b = e.target.closest('[data-c]'); if (b) FX.copy(b.dataset.c, 'Command copied!'); });
}
$('cmdInput').addEventListener('keydown', e => { if (e.key === 'Enter') sendCmd(); });

/* files */
const fileInput = $('fileInput');
const join = n => folder ? folder + '/' + n : n;
let selectMode = false, selected = new Set();
function toggleSelectMode(on){
  selectMode = on; selected.clear();
  $('fileToolbarNormal').classList.toggle('hide', on);
  $('fileToolbarSelect').classList.toggle('hide', !on);
  $('selAllChk').checked = false;
  updateSelCount();
  loadFiles(folder);
}
function updateSelCount(){
  $('selCount').textContent = selected.size + ' selected';
  $('btnDelSel').disabled = selected.size === 0;
  $('btnDlSel').disabled = selected.size === 0;
}
async function downloadSelected(){
  if (!selected.size) return;
  const names = [...selected].map(join);
  if (names.length === 1) { location.href = '/api/download?' + q('filename=' + encodeURIComponent(names[0])); return; }
  const t = FX.toast('Preparing download...', 'info', 0);
  try {
    const r = await fetch('/api/files/download_many', {method:'POST', headers:{'X-FX':'1', 'Content-Type':'application/json'}, credentials:'same-origin', body:JSON.stringify({server:curId, filenames:names})});
    t.remove();
    if (!r.ok) { let j = {}; try { j = await r.json(); } catch (e) {} return FX.toast(j.msg || 'Download failed', 'error'); }
    const blob = await r.blob();
    const cd = r.headers.get('Content-Disposition') || '';
    const m = cd.match(/filename="?([^";]+)"?/);
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a'); a.href = url; a.download = m ? m[1] : 'files.zip';
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
  } catch (e) { t.remove(); FX.toast('Connection failed', 'error'); }
}
$('selAllChk').addEventListener('change', e => {
  selected.clear();
  if (e.target.checked) $('fileList').querySelectorAll('.frow[data-n]').forEach(r => selected.add(r.dataset.n));
  renderCheckStates(); updateSelCount();
});
function renderCheckStates(){
  $('fileList').querySelectorAll('.frow[data-n]').forEach(r => { const cb = r.querySelector('.selchk'); if (cb) cb.checked = selected.has(r.dataset.n); });
}
async function deleteSelected(){
  if (!selected.size) return;
  const n = selected.size;
  if (!await FX.confirm({title:'Delete ' + n + ' item' + (n > 1 ? 's' : '') + '?', text:'This cannot be undone.', ok:'Delete', danger:true})) return;
  const j = await FX.api('/api/files/delete_many', {body:{server:curId, filenames:[...selected].map(join)}});
  if (j.status === 'success') {
    FX.toast('Deleted ' + j.deleted + ' item(s)' + (j.failed && j.failed.length ? ', ' + j.failed.length + ' failed' : ''), 'success', 2000);
  } else FX.toast(j.msg, 'error');
  toggleSelectMode(false);
}
function crumbs(){
  let acc = '', h = '<i class="fas fa-folder-open" style="color:#d946ef"></i><a data-p="">root</a>';
  folder.split('/').filter(Boolean).forEach(p => { acc += (acc ? '/' : '') + p; h += '<span class="faint">/</span><a data-p="' + FX.esc(acc) + '">' + FX.esc(p) + '</a>'; });
  $('crumbs').innerHTML = h;
}
$('crumbs').addEventListener('click', e => { const a = e.target.closest('a[data-p]'); if (a) loadFiles(a.dataset.p); });
async function loadFiles(f){
  if ((f || '') !== folder) { selected.clear(); if (selectMode) $('selAllChk').checked = false; }
  folder = f || ''; crumbs();
  const j = await FX.api('/api/files?' + q('folder=' + encodeURIComponent(folder)));
  const box = $('fileList');
  if (j.status !== 'success') { box.innerHTML = '<div class="empty">' + FX.esc(j.msg) + '</div>'; return; }
  let h = '';
  if (folder) h += '<div class="frow" data-up="1"><div class="fi2"><i class="fas fa-arrow-turn-up faint"></i></div><div class="fn muted">.. back</div></div>';
  if (!j.files.length) h += '<div class="empty"><i class="fas fa-folder-open"></i>This folder is empty.<div class="mt2"><button class="btn btn-primary btn-sm" onclick="fileInput.click()"><i class="fas fa-upload"></i> Upload files</button></div></div>';
  j.files.forEach(f => {
    const n = FX.esc(f.name);
    const ico = f.is_dir ? '<i class="fas fa-folder" style="color:#d946ef"></i>' : '<i class="' + fileIco(f.name) + '" style="color:' + (f.runnable ? '#8b5cf6' : f.name.endsWith('.zip') ? '#a78bfa' : '#e879f9') + '"></i>';
    const chk = selectMode ? '<label class="fi2" style="cursor:pointer" onclick="event.stopPropagation()"><input type="checkbox" class="selchk" ' + (selected.has(f.name) ? 'checked' : '') + '></label>' : '';
    const more = selectMode ? '' : '<button class="iconbtn" style="width:34px;height:34px;border-radius:11px" data-more="1" aria-label="Options"><i class="fas fa-ellipsis-vertical"></i></button>';
    h += '<div class="frow" data-n="' + n + '" data-d="' + (f.is_dir ? 1 : 0) + '">' + chk + '<div class="fi2">' + ico + '</div><div class="grow" style="min-width:0"><div class="fn">' + n + '</div><div class="fm">' + (f.is_dir ? 'Folder' : FX.bytes(f.size)) + ' · ' + f.modified + '</div></div>' + more + '</div>';
  });
  box.innerHTML = h;
  if (selectMode) updateSelCount();
}
$('fileList').addEventListener('click', e => {
  const r = e.target.closest('.frow'); if (!r) return;
  if (r.dataset.up) return loadFiles(folder.split('/').slice(0, -1).join('/'));
  const name = r.dataset.n, isDir = r.dataset.d === '1';
  if (selectMode) {
    if (selected.has(name)) selected.delete(name); else selected.add(name);
    const cb = r.querySelector('.selchk'); if (cb) cb.checked = selected.has(name);
    $('selAllChk').checked = false; updateSelCount();
    return;
  }
  if (isDir && !e.target.closest('[data-more]')) return loadFiles(join(name));
  fileSheet(name, isDir);
});
function fileSheet(name, isDir){
  const path = join(name), zip = name.toLowerCase().endsWith('.zip'), run = !isDir && /\.(py|js|sh)$/i.test(name);
  const m = FX.modal({title:'<i class="' + (isDir ? 'fas fa-folder' : fileIco(name)) + '" style="color:#8b5cf6"></i> &nbsp;' + FX.esc(name),
    body:'<div class="actsheet">' +
      (run ? '<button class="btn" data-a="main"><i class="fas fa-bullseye" style="color:#e879f9"></i> Set as main file</button>' : '') +
      (!isDir && !zip ? '<button class="btn" data-a="edit"><i class="fas fa-pen" style="color:#8b5cf6"></i> Edit</button>' : '') +
      (zip ? '<button class="btn" data-a="unzip"><i class="fas fa-box-open" style="color:#a78bfa"></i> Extract here</button>' : '') +
      (!isDir ? '<button class="btn" data-a="dl"><i class="fas fa-download" style="color:#8b5cf6"></i> Download</button>' : '') +
      '<button class="btn" data-a="ren"><i class="fas fa-i-cursor" style="color:#d946ef"></i> Rename</button>' +
      '<button class="btn" data-a="del" style="border-color:rgba(251,113,133,.4)"><i class="fas fa-trash" style="color:#fb7185"></i> Delete</button></div>'});
  m.el.addEventListener('click', async e => {
    const b = e.target.closest('[data-a]'); if (!b) return; const a = b.dataset.a; m.close();
    if (a === 'edit') editFile(path);
    else if (a === 'main') { const j = await FX.api('/api/servers/' + curId, {method:'PUT', body:{main_file:path}}); FX.toast(j.status === 'success' ? 'Main file updated' : j.msg, j.status === 'success' ? 'success' : 'error'); refresh(); }
    else if (a === 'dl') location.href = '/api/download?' + q('filename=' + encodeURIComponent(path));
    else if (a === 'unzip') { const j = await FX.api('/api/unzip', {body:{server:curId, filename:path}}); FX.toast(j.msg || 'Done', j.status === 'success' ? 'success' : 'error'); loadFiles(folder); }
    else if (a === 'ren') {
      const nn = await FX.prompt({title:'Rename', label:'New name', value:name, ok:'Rename'}); if (!nn || nn === name) return;
      const j = await FX.api('/api/rename', {body:{server:curId, old_name:path, new_name:join(nn)}}); if (j.status !== 'success') FX.toast(j.msg, 'error'); loadFiles(folder); refresh();
    } else if (a === 'del') {
      if (!await FX.confirm({title:'Delete "' + FX.esc(name) + '"?', text:'This cannot be undone.', ok:'Delete', danger:true})) return;
      await FX.api('/api/file', {method:'DELETE', body:{server:curId, filename:path}}); FX.toast('Deleted', 'success', 1500); loadFiles(folder);
    }
  });
}
async function newFolder(){
  const n = await FX.prompt({title:'New folder', label:'Folder name', ok:'Create'}); if (!n) return;
  const j = await FX.api('/api/create_folder', {body:{server:curId, foldername:join(n)}}); if (j.status !== 'success') FX.toast(j.msg, 'error'); loadFiles(folder);
}
async function newFile(){
  const n = await FX.prompt({title:'New file', label:'File name (e.g. bot.py)', ok:'Create'}); if (!n) return;
  const j = await FX.api('/api/file', {body:{server:curId, filename:join(n), content:''}});
  if (j.status !== 'success') return FX.toast(j.msg, 'error'); loadFiles(folder); editFile(join(n));
}
async function editFile(path){
  const j = await FX.api('/api/file?' + q('filename=' + encodeURIComponent(path)));
  if (j.status !== 'success') return FX.toast(j.msg, 'error');
  const m = FX.modal({title:'<i class="fas fa-pen" style="color:#8b5cf6"></i> &nbsp;' + FX.esc(path), size:'wide', sticky:true,
    body:'<textarea class="editor" id="edTxt" spellcheck="false"></textarea>',
    foot:'<span class="tiny faint hide-m" style="margin-right:auto">Ctrl+S to save</span><button class="btn" data-c>Close</button><button class="btn btn-primary" data-s><i class="fas fa-floppy-disk"></i> Save</button>'});
  const ta = m.q('#edTxt'); ta.value = j.content;
  const save = async () => { const r = await FX.api('/api/file', {body:{server:curId, filename:path, content:ta.value}}); FX.toast(r.status === 'success' ? 'Saved' : r.msg, r.status === 'success' ? 'success' : 'error', 1800); };
  m.q('[data-s]').onclick = save; m.q('[data-c]').onclick = m.close;
  ta.addEventListener('keydown', e => { if ((e.ctrlKey || e.metaKey) && e.key === 's') { e.preventDefault(); save(); } if (e.key === 'Tab') { e.preventDefault(); ta.setRangeText('    ', ta.selectionStart, ta.selectionEnd, 'end'); } });
}
async function upload(files){
  if (!files.length) return;
  const t = FX.toast('Uploading ' + files.length + ' file(s) ...', 'info', 0);
  const j = await FX.upload(files, {server:curId, folder:folder, onProgress:(pc, nm) => { const g = t.querySelector('.grow'); if (g) g.textContent = 'Uploading ' + nm + ' - ' + pc + '%'; }}); t.remove();
  if (j.status === 'success') {
    FX.toast('Uploaded ' + j.saved + ' file(s)', 'success');
    if (j.auto_installed && j.auto_installed.length) FX.toast('Auto-detected & queued for install: ' + j.auto_installed.join(', '), 'info', 3500);
  } else FX.toast(j.msg, 'error');
  fileInput.value = ''; loadFiles(folder); refresh();
}
fileInput.onchange = () => upload(fileInput.files);
const dz = $('dropzone');
['dragenter', 'dragover'].forEach(ev => dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.add('over'); }));
['dragleave', 'drop'].forEach(ev => dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.remove('over'); }));
dz.addEventListener('drop', e => upload(e.dataTransfer.files));

/* github */
async function loadGit(){ const j = await FX.api('/api/github/logs?' + q()); if (j.status === 'success') { const b = $('gitLogs'); b.textContent = j.logs || 'Ready for deployment...'; b.scrollTop = b.scrollHeight; } }
async function deploy(){
  const url = $('ghUrl').value.trim(); if (!url) return FX.toast('Enter the repository URL', 'warning');
  const j = await FX.api('/api/github/deploy', {body:{server:curId, repo_url:url, access_token:$('ghToken').value.trim()}});
  FX.toast(j.msg, j.status === 'success' ? 'success' : 'error'); loadGit();
}
async function clearGit(){ await FX.api('/api/github/clear_logs', {body:{server:curId}}); $('gitLogs').textContent = 'Ready for deployment...'; }
setInterval(() => { if (curId && curTab === 'github' && !document.hidden) loadGit(); }, 2000);

/* settings */
async function loadSettingsFields(){
  const s = srvById(curId); if (!s) return;
  $('eName').value = s.name; $('eMain').value = s.main_file; $('eReq').value = s.requirements_file || ''; $('eInstall').checked = s.auto_install;
  const j = await FX.api('/api/all_runnable?' + q()); if (j.status === 'success') $('mainList').innerHTML = j.files.map(f => '<option value="' + FX.esc(f) + '">').join('');
}
async function saveServer(){
  const j = await FX.api('/api/servers/' + curId, {method:'PUT', body:{name:$('eName').value, main_file:$('eMain').value, requirements_file:$('eReq').value, auto_install:$('eInstall').checked}});
  FX.toast(j.status === 'success' ? 'Settings saved' : j.msg, j.status === 'success' ? 'success' : 'error'); refresh();
}
async function deleteServer(){
  const s = srvById(curId);
  if (!await FX.confirm({title:'Delete "' + FX.esc(s.name) + '"?', text:'All files and logs of this server will be permanently removed.', ok:'Delete forever', danger:true})) return;
  const j = await FX.api('/api/servers/' + curId, {method:'DELETE', body:{}});
  if (j.status !== 'success') return FX.toast(j.msg, 'error');
  FX.toast('Server deleted', 'success'); curId = null; homeSig = ''; await refresh(); location.hash = '#/';
}

(LOCKED ? Promise.resolve() : refresh()).then(route); loadWallet(false).then(() => { if (!$('pg-home').classList.contains('hide')) renderHome(); }); loadManual(); loadNotifs(); setInterval(() => { if (!document.hidden) loadNotifs(); }, 20000);

/* ---------- notifications ---------- */
let NT = {items: [], unread: 0};
const ntIco = {success:'fa-circle-check', error:'fa-circle-xmark', info:'fa-circle-info'};
function paintDot(){ const d = $('bellDot'); d.textContent = NT.unread > 9 ? '9+' : NT.unread; d.classList.toggle('hide', !NT.unread); }
function renderBell(keepUnread){
  $('bellSub').textContent = NT.unread ? NT.unread + ' new' : '';
  $('bellList').innerHTML = NT.items.length ? NT.items.map(n => '<div class="nt ' + (n.kind || 'info') + (n.read ? '' : ' un') + '"><i class="fas ' + (ntIco[n.kind] || ntIco.info) + '"></i><div><div>' + FX.esc(n.text) + '</div><div class="d">' + FX.esc((n.t || '').replace('T', ' ').slice(0, 16)) + '</div></div></div>').join('') : '<div class="empty" style="padding:24px"><i class="fas fa-bell-slash"></i>No notifications yet</div>';
}
async function loadNotifs(){
  const j = await FX.api('/api/notifications', {quiet:true}); if (j.status !== 'success') return;
  if (j.unread > NT.unread && NT.items.length) { const n = j.items[0]; if (n) FX.toast(n.text, n.kind === 'error' ? 'error' : n.kind === 'success' ? 'success' : 'info', 5000); }
  NT = j; paintDot(); if ($('bellMenu').classList.contains('open')) renderBell();
}
async function openBell(){
  FX.menu('bellMenu'); renderBell();
  if (NT.unread && $('bellMenu').classList.contains('open')) { await FX.api('/api/notifications/read', {body:{}, quiet:true}); NT.unread = 0; paintDot(); }
}

/* ---------- manual payment ---------- */
let M = {enabled: false, methods: [], instructions: '', requests: []};
const stBadge = s => s === 'approved' ? '<span class="badge b-ok">Approved</span>' : s === 'pending' ? '<span class="badge b-warn">Pending</span>' : '<span class="badge b-bad">Rejected</span>';
async function loadManual(){
  const j = await FX.api('/api/manual', {quiet:true}); if (j.status !== 'success') return; M = j;
  $('manPrev').innerHTML = M.methods.map(m => '<div class="meth"><i style="background:' + FX.esc(m.color || '#8b5cf6') + '"></i>' + FX.esc(m.name) + '</div>').join('');
  $('manBtn').disabled = !M.enabled; $('manBtn').style.display = M.enabled ? '' : 'none';
  if (!M.enabled) $('manPrev').innerHTML = '<div class="small muted" style="grid-column:1/-1">Manual payment is not available right now. Use online payment or a redeem code.</div>';
  $('manList').innerHTML = M.requests.length ? M.requests.map(r => '<div class="mreq"><div style="min-width:0;flex:1"><div class="bold">' + FX.esc(r.kind === 'plan' ? r.plan + ' plan' : 'Add money') + ' · ' + W.currency + (+r.amount).toFixed(2) + '</div><div class="tiny faint mono">' + FX.esc(r.method) + ' · ' + FX.esc(r.trx) + ' · ' + FX.esc((r.created || '').replace('T', ' ').slice(0, 16)) + (r.reason ? ' · ' + FX.esc(r.reason) : '') + '</div></div>' + stBadge(r.status) + '</div>').join('') : '<div class="empty" style="padding:18px"><i class="fas fa-inbox"></i>No requests yet.</div>';
}
function openManual(o){
  if (!M.enabled) return FX.toast('Manual payment is not available right now.', 'warning');
  const isPlan = o.kind === 'plan'; let sel = M.methods[0];
  const amtHtml = isPlan ? '<div class="psum"><div class="ic">' + FX.esc(o.icon || '💎') + '</div><div><b>' + FX.esc(o.plan) + ' plan</b><div class="tiny muted">Send exactly this amount</div></div><div class="pr gtext">' + W.currency + (+o.amount) + '</div></div>'
    : '<div class="field"><label>AMOUNT (' + W.currency + ')</label><input class="input" id="mAmt" type="number" inputmode="decimal" min="' + W.min_add + '" max="' + W.max_add + '" placeholder="Min ' + W.currency + W.min_add + '"></div>';
  const m = FX.modal({title:'<i class="fas fa-hand-holding-dollar" style="color:var(--sky)"></i> &nbsp;Manual payment', size:'', body:
    '<p class="small muted mb2">' + FX.esc(M.instructions) + '</p>' + amtHtml +
    '<div class="label">1. SEND MONEY TO</div><div class="meths" id="mMeths">' + M.methods.map((x, i) => '<button type="button" class="meth' + (i ? '' : ' on') + '" data-i="' + i + '"><i style="background:' + FX.esc(x.color || '#8b5cf6') + '"></i>' + FX.esc(x.name) + '</button>').join('') + '</div>' +
    '<div class="mnum" id="mNum"></div>' +
    '<div class="label">2. THEN CONFIRM YOUR PAYMENT</div><div class="two-c"><div class="field"><label>YOUR NUMBER</label><input class="input mono" id="mSender" inputmode="tel" placeholder="01XXXXXXXXX" maxlength="20"></div><div class="field"><label>TRANSACTION ID</label><input class="input mono" id="mTrx" placeholder="e.g. 9A7B6C5D4E" maxlength="30" style="text-transform:uppercase" autocapitalize="characters"></div></div>',
    foot:'<button class="btn" data-no>Cancel</button><button class="btn btn-primary" data-go><i class="fas fa-paper-plane"></i> Submit request</button>'});
  const paint = () => { m.q('#mNum').innerHTML = '<div style="flex:1"><small>' + FX.esc(sel.name) + ' · ' + FX.esc(sel.type || 'Send Money') + '</small><code>' + FX.esc(sel.number) + '</code></div><button class="btn btn-sm" data-cp><i class="fas fa-copy"></i> Copy</button>'; m.q('[data-cp]').onclick = () => FX.copy(sel.number, 'Number copied'); };
  paint();
  m.q('#mMeths').onclick = e => { const b = e.target.closest('[data-i]'); if (!b) return; sel = M.methods[+b.dataset.i]; m.el.querySelectorAll('#mMeths .meth').forEach(x => x.classList.toggle('on', x === b)); paint(); };
  m.q('[data-no]').onclick = m.close;
  m.q('[data-go]').onclick = async () => {
    const body = {kind:o.kind, plan:o.plan, method:sel.name, sender:m.q('#mSender').value.trim(), trx:m.q('#mTrx').value.trim()};
    if (!isPlan) { body.amount = parseFloat(m.q('#mAmt').value); if (!(body.amount >= W.min_add && body.amount <= W.max_add)) return FX.toast('Enter an amount between ' + W.currency + W.min_add + ' and ' + W.currency + W.max_add, 'warning'); }
    const b = m.q('[data-go]'); b.disabled = true;
    const j = await FX.api('/api/manual/submit', {body}); b.disabled = false;
    if (j.status !== 'success') return FX.toast(j.msg || 'Could not submit', 'error');
    m.close(); FX.toast(j.msg, 'success', 5000); loadManual(); loadNotifs(); if (!isPlan) location.hash = '#/wallet';
  };
}

/* ---------- choose a plan: wallet / online / manual ---------- */
async function choosePlan(name){
  const pl = PLANS.find(x => x.name.toLowerCase() === String(name).toLowerCase()); if (!pl) return;
  if (!(pl.amount > 0)) { if (await FX.confirm({title:'Activate ' + FX.esc(pl.name) + '?', text:'This plan is free and activates instantly.', ok:'Activate'})) buyPlan(pl.name, null); return; }
  await Promise.all([loadWallet(false), loadManual()]);
  const bal = +W.balance || 0, need = Math.max(0, pl.amount - bal), can = need <= 0;
  const m = FX.modal({title:'<i class="fas fa-crown" style="color:var(--sky)"></i> &nbsp;Buy plan', body:
    '<div class="psum"><div class="ic">' + FX.esc(pl.icon || '💎') + '</div><div><b>' + FX.esc(pl.name) + '</b><div class="tiny muted">' + FX.esc(pl.sub || '') + ' · ' + (pl.duration_days || '∞') + ' days</div></div><div class="pr gtext">' + W.currency + pl.amount + '</div></div>' +
    '<div class="label">CHOOSE HOW TO PAY</div>' +
    '<button class="opt' + (can ? '' : ' off') + '" data-o="wallet"><div class="oi"><i class="fas fa-wallet"></i></div><div><b>Pay with wallet</b><span>' + (can ? 'Balance ' + W.currency + fmtMoney(bal) + ' · instant activation' : 'Balance ' + W.currency + fmtMoney(bal) + ' — you need ' + W.currency + fmtMoney(need) + ' more') + '</span></div><i class="fas fa-chevron-right go"></i></button>' +
    (can ? '' : '<button class="opt" data-o="add"><div class="oi"><i class="fas fa-circle-plus"></i></div><div><b>Add money to wallet</b><span>Top up first, then buy this plan</span></div><i class="fas fa-chevron-right go"></i></button>') +
    (W.gateway ? '<button class="opt" data-o="online"><div class="oi"><i class="fas fa-credit-card"></i></div><div><b>Pay online</b><span>Secure checkout · activates automatically</span></div><i class="fas fa-chevron-right go"></i></button>' : '') +
    (M.enabled ? '<button class="opt" data-o="manual"><div class="oi"><i class="fas fa-hand-holding-dollar"></i></div><div><b>Pay manually</b><span>' + M.methods.map(x => FX.esc(x.name)).join(' · ') + ' — approved by admin</span></div><i class="fas fa-chevron-right go"></i></button>' : '')});
  m.el.addEventListener('click', async e => {
    const b = e.target.closest('[data-o]'); if (!b || b.classList.contains('off')) return; const o = b.dataset.o; m.close();
    if (o === 'wallet') buyPlan(pl.name, null, true);
    else if (o === 'online') buyPlan(pl.name, null, false);
    else if (o === 'add') { location.hash = '#/wallet'; setTimeout(() => { $('addAmt').value = Math.max(W.min_add, Math.ceil(need)); syncQuick(); focusAdd(); }, 300); }
    else if (o === 'manual') openManual({kind:'plan', plan:pl.name, amount:pl.amount, icon:pl.icon});
  });
}

/* ---------- account ---------- */
let AC = null;
async function loadAccount(){
  const j = await FX.api('/api/account', {quiet:true}); if (j.status !== 'success') return; AC = j;
  $('acName').value = j.name; $('acAv').textContent = (j.name || 'U').slice(0, 1).toUpperCase();
  $('acEmail').textContent = j.email || j.google_email || 'No email on this account'; $('acSince').textContent = 'Member since ' + (j.created || '').slice(0, 10) + ' · ' + j.logins + ' logins';
  $('acEmailF').classList.toggle('hide', j.has_password); $('acCurF').classList.toggle('hide', !j.has_password);
  $('acNewL').textContent = j.has_password ? 'NEW PASSWORD' : 'CREATE A PASSWORD'; $('acPwBtn').textContent = j.has_password ? 'Change password' : 'Save password';
  if (!j.has_password && j.email) $('acEmailIn').value = j.email;
  const via = {password:'fa-key', signup:'fa-user-plus', google:'fa-google', code:'fa-ticket'};
  $('acLog').innerHTML = (j.log || []).length ? j.log.map(l => '<div class="logrow"><i class="' + (l.via === 'google' ? 'fab' : 'fas') + ' ' + (via[l.via] || 'fa-key') + '"></i><div class="grow" style="min-width:0"><div class="ellipsis">' + FX.esc((l.ua || '').slice(0, 60) || 'Unknown device') + '</div><div class="tiny faint">' + FX.esc((l.t || '').replace('T', ' ').slice(0, 16)) + ' · ' + FX.esc(l.ip) + '</div></div><span class="badge b-mute">' + FX.esc(l.via) + '</span></div>').join('') : '<div class="empty" style="padding:18px">No activity yet.</div>';
}
async function saveProfile(){
  const j = await FX.api('/api/account/profile', {body:{name:$('acName').value}});
  FX.toast(j.status === 'success' ? j.msg : j.msg, j.status === 'success' ? 'success' : 'error'); if (j.status === 'success') { P.name = j.name; $('hdrName').textContent = j.name; loadAccount(); }
}
async function savePassword(){
  const body = {current:$('acCur').value, new:$('acNew').value}; if (!AC || !AC.has_password) body.email = $('acEmailIn').value.trim();
  const j = await FX.api('/api/account/password', {body});
  FX.toast(j.status === 'success' ? j.msg : j.msg, j.status === 'success' ? 'success' : 'error');
  if (j.status === 'success') { $('acCur').value = ''; $('acNew').value = ''; loadAccount(); }
}
</script>
</body>
</html>
''',
    'error.html': r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{{ site.brand }}</title>
{% include '_theme.html' %}
</head>
<body>
<div class="auth-wrap">
  <div class="auth rise center">
    {% if error_type == 'expired' %}
      <div class="mark" style="width:70px;height:70px;border-radius:24px;font-size:1.7rem;margin:0 auto 16px;background:linear-gradient(135deg,#f0abfc,#c026d3)"><i class="fas fa-hourglass-end"></i></div>
      <h1 style="font-size:1.4rem">Panel Expired</h1>
      <p class="muted small mt2">This registration code has expired and your scripts were stopped. Renew it to continue — your files are kept safe.</p>
    {% elif error_type == 'suspended' %}
      <div class="mark" style="width:70px;height:70px;border-radius:24px;font-size:1.7rem;margin:0 auto 16px;background:linear-gradient(135deg,#fb7185,#e11d48);color:#fff"><i class="fas fa-ban"></i></div>
      <h1 style="font-size:1.4rem">Panel Suspended</h1>
      <p class="muted small mt2">This panel has been suspended by the administrator. Please contact support.</p>
    {% elif error_type == 'banned' %}
      <div class="ban-icon" style="margin:0 auto 18px"><i class="fas fa-ban"></i></div>
      <h1 style="font-size:2rem;color:#fecdd3;text-shadow:0 2px 18px rgba(225,29,72,.5)">আপনাকে ব্যান করা হয়েছে</h1>
      <div class="small bold" style="color:#fda4af;margin:4px 0 16px">YOU HAVE BEEN BANNED</div>
      {% if panel and panel.ban_reason %}
      <div class="ban-why" style="margin:0 auto 10px;max-width:420px">{{ panel.ban_reason }}</div>
      {% endif %}
      <p class="muted small mt2">এই হোস্টিং থেকে কোনো ফাইল চুরি করা যাবে না। This account has been banned by the administrator. Please contact support if you think this is a mistake.</p>
    {% elif error_type == '500' %}
      <div class="mark" style="width:70px;height:70px;border-radius:24px;font-size:1.7rem;margin:0 auto 16px;background:linear-gradient(135deg,#fb7185,#e11d48);color:#fff"><i class="fas fa-triangle-exclamation"></i></div>
      <h1 style="font-size:1.4rem">Something went wrong</h1>
      <p class="muted small mt2">An unexpected error happened. It has been logged - please try again, or contact support if it keeps happening.</p>
    {% else %}
      <div class="mark" style="width:70px;height:70px;border-radius:24px;font-size:1.7rem;margin:0 auto 16px"><i class="fas fa-compass"></i></div>
      <h1 style="font-size:1.4rem">Page not found</h1>
      <p class="muted small mt2">The page you are looking for does not exist.</p>
    {% endif %}
    <div class="flex gap2 justify-center wrap mt3">
      <a href="/login" class="btn btn-primary"><i class="fas fa-key"></i> Enter code</a>
      {% if site.links.support %}<a href="{{ site.links.support }}" target="_blank" rel="noopener" class="btn"><i class="fab fa-telegram"></i> Support</a>{% endif %}
      <a href="/" class="btn"><i class="fas fa-house"></i> Home</a>
    </div>
  </div>
</div>
</body>
</html>
''',
    'landing.html': r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{{ site.brand }} — {{ site.tagline }}</title>
<meta name="description" content="{{ site.hero_sub }}">
{% include '_theme.html' %}
<style>
section{position:relative}
.nav-links{display:flex;gap:6px}
.nav-links a{padding:.5rem .9rem;border-radius:12px;font-size:.82rem;font-weight:600;color:var(--muted);transition:.2s}
.nav-links a:hover{color:#fff;background:rgba(255,255,255,.06)}
.burger{display:none}
@media(max-width:560px){.mrow .bar{display:none}.mrow .s{white-space:nowrap}.topbar .in a .tiny{display:none}.hero-title{word-break:break-word}.codeform{flex-direction:column}.codeform input{padding:12px 14px}}
@media(max-width:860px){.nav-links{display:none}.burger{display:grid}.nav-cta .hide-m{display:none}}
.mobile-nav{display:none;padding:10px 16px 16px;border-top:1px solid var(--line)}
.mobile-nav.open{display:flex;flex-direction:column;gap:4px}
.mobile-nav a{padding:.7rem .9rem;border-radius:12px;font-weight:600;font-size:.88rem}.mobile-nav a:hover{background:rgba(255,255,255,.06)}

.hero{padding:72px 0 40px;overflow-x:clip}
.hero-grid{display:grid;grid-template-columns:1.05fr .95fr;gap:48px;align-items:center}
@media(max-width:960px){.hero-grid{grid-template-columns:minmax(0,1fr);gap:40px}.hero-grid>*{min-width:0}.hero{padding-top:48px}}
.eyebrow{display:inline-flex;align-items:center;gap:.6rem;padding:.4rem .9rem;border-radius:999px;font-size:.74rem;font-weight:600;color:#f3e8ff;background:rgba(139,92,246,.1);border:1px solid rgba(139,92,246,.3)}
.eyebrow .dot{width:7px;height:7px;border-radius:50%;background:var(--cyan);box-shadow:0 0 12px var(--cyan);animation:blink 1.6s infinite}
h1.hero-title{font-size:clamp(2.2rem,5.4vw,3.9rem);line-height:1.08;font-weight:800;letter-spacing:-.025em;margin:20px 0 18px}
.hero-sub{font-size:1.02rem;color:var(--muted);max-width:560px;line-height:1.75}
.codeform{display:flex;gap:8px;margin-top:26px;padding:7px;border-radius:20px;max-width:520px;background:rgba(255,255,255,.05);border:1px solid var(--line-2);-webkit-backdrop-filter:blur(14px);backdrop-filter:blur(14px)}
.codeform input{flex:1;min-width:0;background:transparent;border:0;outline:0;color:var(--text);font:600 .95rem var(--mono);letter-spacing:.1em;padding:0 14px;text-transform:uppercase}
.codeform input::placeholder{color:#6b778c;letter-spacing:.08em}
.stats{display:flex;gap:34px;margin-top:34px;flex-wrap:wrap}
.stats .v{font-size:1.7rem;font-weight:800;line-height:1.1}.stats .l{font-size:.74rem;color:var(--muted);margin-top:2px}

/* hero mock */
.mock{position:relative;border-radius:28px;padding:0;overflow:hidden;background:linear-gradient(170deg,rgba(26,35,52,.92),rgba(12,16,25,.96));border:1px solid var(--line-2);box-shadow:0 50px 120px rgba(0,0,0,.65),0 0 90px rgba(139,92,246,.18);transform:perspective(1400px) rotateY(-6deg) rotateX(3deg);transition:transform .6s}
.mock:hover{transform:perspective(1400px) rotateY(0) rotateX(0)}
@media(max-width:960px){.mock{transform:none}}
.mock .bar-top{display:flex;align-items:center;gap:7px;padding:13px 16px;border-bottom:1px solid var(--line);background:rgba(255,255,255,.03)}
.mock .bar-top i{width:10px;height:10px;border-radius:50%}
.mock .bar-top span{margin-left:10px;font-size:.7rem;color:var(--muted);font-family:var(--mono)}
.mock .body{padding:16px;display:flex;flex-direction:column;gap:10px}
.mrow{display:flex;align-items:center;gap:12px;padding:11px 13px;border-radius:16px;background:rgba(255,255,255,.04);border:1px solid var(--line)}
.mrow .ic{width:34px;height:34px;border-radius:11px;display:grid;place-items:center;background:var(--ok-bg);color:var(--ok);font-size:.95rem}
.mrow .n{font:600 .8rem var(--mono)}.mrow .s{font-size:.66rem;color:var(--muted)}
.mrow .bar{width:70px;height:5px;margin-left:auto}
.mterm{font:.7rem/1.7 var(--mono);color:#f5d0fe;background:rgba(6,9,15,.85);border:1px solid var(--line);border-radius:16px;padding:13px 15px;min-height:112px}
.mterm .g{color:#6ee7b7}.mterm .c{display:inline-block;width:7px;height:13px;background:var(--cyan);vertical-align:-2px;animation:blink 1s infinite}
.float{position:absolute;padding:9px 14px;border-radius:16px;font-size:.72rem;font-weight:600;background:rgba(15,21,32,.92);border:1px solid var(--line-2);box-shadow:0 18px 40px rgba(0,0,0,.5);display:flex;align-items:center;gap:8px;animation:bob 5s ease-in-out infinite}
.float i{color:var(--sky)}
@keyframes bob{50%{transform:translateY(-8px)}}

/* hero visual: terminal box sits below the text, centred and evenly spaced */
.hero-visual{position:relative;min-width:0}
.float.f-top{top:-18px;left:-10px}
.float.f-bot{bottom:-16px;right:-6px;animation-delay:-2.5s}
.topbar .tiny{white-space:nowrap}
@media(max-width:960px){
  .hero-visual{width:100%;max-width:560px;margin:28px auto 0;display:flex;flex-direction:column;align-items:center;gap:14px}
  .hero-visual .mock{width:100%;flex:0 0 auto;transform:none}
  .float,.float.f-top,.float.f-bot{position:static;top:auto;left:auto;right:auto;bottom:auto;animation:none;align-self:center;display:inline-flex}
}
@media(max-width:700px){.topbar .in a .tiny{display:none}}
@media(max-width:560px){.mrow{padding:10px}.mrow .n{font-size:.76rem}.mterm{font-size:.66rem;padding:12px}.stats{gap:24px}}

/* sections */
.sec{padding:84px 0}
.sec-head{text-align:center;max-width:640px;margin:0 auto 48px}
.sec-head h2{font-size:clamp(1.7rem,3.6vw,2.5rem);font-weight:800;letter-spacing:-.02em;line-height:1.15}
.sec-head p{color:var(--muted);margin-top:12px}
.fi{width:52px;height:52px;border-radius:17px;display:grid;place-items:center;font-size:1.3rem;margin-bottom:16px;color:var(--sky);background:linear-gradient(145deg,rgba(217,70,239,.22),rgba(244,63,94,.1));box-shadow:inset 0 0 0 1px rgba(167,139,250,.3)}
.feat h3{font-size:1.02rem;font-weight:700;margin-bottom:6px}.feat p{font-size:.84rem;color:var(--muted)}
.steps{display:grid;grid-template-columns:repeat(3,1fr);gap:18px;counter-reset:s}
@media(max-width:800px){.steps{grid-template-columns:1fr}}
.step{counter-increment:s;text-align:center}
.step::before{content:counter(s);display:grid;place-items:center;width:54px;height:54px;border-radius:50%;margin:0 auto 16px;font-weight:800;font-size:1.2rem;color:#1e1033;background:var(--grad);box-shadow:0 0 36px rgba(139,92,246,.5)}
.price{display:flex;flex-direction:column;text-align:center;padding:30px 26px}
.price.hot{background:linear-gradient(160deg,rgba(139,92,246,.18),rgba(255,255,255,.03));box-shadow:inset 0 1px 0 rgba(255,255,255,.14),0 30px 90px rgba(244,63,94,.28)}
.price .amt{font-size:2.6rem;font-weight:800;margin:6px 0 18px;line-height:1}
.price ul{list-style:none;text-align:left;margin:0 0 26px;display:flex;flex-direction:column;gap:11px;font-size:.84rem;color:var(--muted);flex:1}
.price li i{color:var(--ok);margin-right:10px}
.ribbon{position:absolute;top:-13px;left:50%;transform:translateX(-50%);padding:.3rem .9rem;border-radius:999px;font-size:.68rem;font-weight:800;letter-spacing:.08em;color:#1e1033;background:var(--grad);box-shadow:0 8px 24px rgba(139,92,246,.5);white-space:nowrap;z-index:2}
details.faq{border-radius:20px;padding:0 22px;background:rgba(255,255,255,.035);border:1px solid var(--line);transition:.25s;margin-bottom:12px}
details.faq[open]{border-color:var(--line-2);background:rgba(139,92,246,.06)}
details.faq summary{cursor:pointer;list-style:none;padding:18px 0;font-weight:600;font-size:.92rem;display:flex;justify-content:space-between;align-items:center;gap:12px}
details.faq summary::-webkit-details-marker{display:none}
details.faq summary i{color:var(--sky);transition:.25s}details.faq[open] summary i{transform:rotate(45deg)}
details.faq p{padding:0 0 18px;color:var(--muted);font-size:.86rem}
.cta{text-align:center;padding:56px 24px;border-radius:34px;background:linear-gradient(135deg,rgba(217,70,239,.16),rgba(244,63,94,.1));border:1px solid var(--line-2);box-shadow:0 0 100px rgba(139,92,246,.14)}
footer{border-top:1px solid var(--line);padding:38px 0;margin-top:30px}
.foot a{color:var(--muted);transition:.2s}.foot a:hover{color:#e879f9}
.reveal{opacity:0;transform:translateY(22px);transition:opacity .8s,transform .8s cubic-bezier(.2,.8,.2,1)}.reveal.in{opacity:1;transform:none}

/* dashboard nav button - compact, integrated into the header */
.dash-btn{display:inline-flex;align-items:center;gap:.5rem;padding:.6rem 1.05rem;border-radius:999px;font-weight:700;font-size:.82rem;letter-spacing:.01em;color:#1e1033;background:var(--grad);box-shadow:0 8px 24px rgba(139,92,246,.35),inset 0 1px 0 rgba(255,255,255,.45);transition:.25s;white-space:nowrap}
.dash-btn:hover{transform:translateY(-2px);filter:brightness(1.08);box-shadow:0 12px 32px rgba(139,92,246,.5),inset 0 1px 0 rgba(255,255,255,.45)}
.dash-btn:active{transform:translateY(0) scale(.97)}
.dash-btn i:last-child{font-size:.72rem;transition:.25s}.dash-btn:hover i:last-child{transform:translateX(4px)}
@media(max-width:480px){.dash-btn .lbl{display:none}.dash-btn{padding:.6rem .75rem}}

/* mandatory-sign-in banner, shown to every signed-out visitor right under the header */
.gate-banner{background:linear-gradient(90deg,rgba(139,92,246,.14),rgba(244,63,94,.11));border-bottom:1px solid rgba(139,92,246,.3)}
.gate-banner-in{max-width:1240px;margin:0 auto;padding:.7rem 14px;display:flex;align-items:center;justify-content:center;gap:14px;flex-wrap:wrap;text-align:center}
.gate-banner-txt{font-size:.84rem;font-weight:700;color:#f3e8ff;display:flex;align-items:center;gap:8px;letter-spacing:.01em}
.gate-banner-btn{min-height:38px;display:flex;align-items:center}
@media(max-width:560px){.gate-banner-in{padding:.5rem 12px;gap:8px;justify-content:space-between}.gate-banner-txt{font-size:.72rem;text-align:left;flex:1;min-width:0}.gate-banner-txt i{display:none}.gate-banner-btn{min-height:0;flex:none}.gate-banner-btn.btn{padding:.4rem .75rem;font-size:.72rem}.hero{padding-top:30px}.hero-cta .btn{flex:1 1 140px;padding:.85rem 1rem}h1.hero-title{font-size:2.1rem}.hero-sub{font-size:.92rem}}
/* account chip */
.acct-chip{display:inline-flex;align-items:center;gap:8px;padding:.25rem .8rem .25rem .3rem;border-radius:999px;background:rgba(255,255,255,.05);border:1px solid var(--line);font-size:.76rem;font-weight:700;color:var(--text);transition:.2s;max-width:190px}
.acct-chip:hover{border-color:var(--line-2)}
.acct-chip .av{width:28px;height:28px;border-radius:50%;object-fit:cover;flex:none;display:grid;place-items:center;background:var(--grad);color:#1e1033;font-weight:800;font-size:.8rem}
.acct-chip span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* wallet section */
.lw-hero{position:relative;overflow:hidden;border-radius:28px;padding:26px;color:#fff;background:radial-gradient(120% 140% at 0% 0%,rgba(217,70,239,.38) 0%,rgba(244,63,94,.22) 38%,rgba(11,15,23,.9) 100%),linear-gradient(135deg,#2a1a3d,#0b0f17);border:1px solid rgba(167,139,250,.35);box-shadow:0 24px 60px rgba(244,63,94,.22),inset 0 1px 0 rgba(255,255,255,.18)}
.lw-hero::before{content:"";position:absolute;right:-70px;top:-90px;width:260px;height:260px;border-radius:50%;background:radial-gradient(circle,rgba(167,139,250,.35),transparent 68%);pointer-events:none}
.lw-hero>*{position:relative;z-index:1}
.lw-top{display:flex;align-items:center;gap:12px}
.lw-top .av{width:46px;height:46px;border-radius:50%;object-fit:cover;display:grid;place-items:center;background:var(--grad);color:#1e1033;font-weight:800;font-size:1.1rem;flex:none}
.lw-top b{display:block;font-size:.98rem}.lw-top span{font-size:.74rem;color:rgba(224,242,254,.7)}
.lw-amt{display:flex;align-items:baseline;gap:6px;margin:20px 0 4px;font-weight:800;line-height:1;font-size:clamp(2.3rem,9vw,3.4rem);letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.lw-amt .cur{font-size:.55em;color:#e879f9}
.lw-sub{font-size:.8rem;color:rgba(224,242,254,.75)}
.lw-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin-top:16px}
@media(max-width:760px){.lw-grid{grid-template-columns:minmax(0,1fr)}}
.lw-h{display:flex;align-items:center;gap:12px;margin-bottom:14px}
.lw-h .ico{width:42px;height:42px;border-radius:14px;display:grid;place-items:center;flex:none;color:var(--sky);background:linear-gradient(145deg,rgba(217,70,239,.22),rgba(244,63,94,.1))}
.lw-h b{display:block;font-size:1rem}.lw-h span{font-size:.74rem;color:var(--muted)}
.lw-qa{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin-bottom:12px}
.lw-qa button{padding:.65rem .2rem;border-radius:14px;font-weight:700;font-size:.86rem;background:rgba(255,255,255,.04);border:1px solid var(--line);color:var(--text);cursor:pointer;transition:.2s}
.lw-qa button:hover{border-color:var(--line-2)}.lw-qa button.on{background:var(--grad);color:#1e1033;border-color:transparent}
.lw-in{position:relative;margin-bottom:12px}.lw-in .sym{position:absolute;left:16px;top:50%;transform:translateY(-50%);font-weight:800;color:var(--sky)}
.lw-in .input{padding-left:36px;font-weight:700;font-size:1.05rem}
.lw-rdm{font-family:var(--mono);letter-spacing:.14em;text-transform:uppercase;font-weight:700;text-align:center;margin-bottom:12px}
.lw-tx{display:flex;align-items:center;gap:12px;padding:11px 2px;border-bottom:1px solid var(--line);font-size:.84rem}
.lw-tx:last-child{border-bottom:0}.lw-tx .n{min-width:0;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600}.lw-tx .d{font-size:.68rem;color:var(--faint)}
.lw-tx .a{font-weight:800;white-space:nowrap}.lw-tx .a.p{color:#6ee7b7}.lw-tx .a.m{color:#fda4af}
.lw-ref{display:flex;align-items:center;gap:8px;margin-top:16px;padding:8px 8px 8px 14px;border-radius:16px;background:rgba(8,11,18,.55);border:1px dashed var(--line-2)}
.lw-ref code{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-family:var(--mono);font-size:.78rem;color:#f3e8ff}
.lw-signup{text-align:center;padding:34px 22px}
.lw-signup .gi{width:64px;height:64px;border-radius:22px;margin:0 auto 14px;display:grid;place-items:center;font-size:1.6rem;color:#1e1033;background:var(--grad)}
#gBtn{display:flex;justify-content:center;margin:18px 0 6px;min-height:44px}
.lw-perks{display:flex;gap:10px;flex-wrap:wrap;justify-content:center;margin-top:14px}
.lw-perks span{font-size:.72rem;color:var(--muted);padding:.3rem .7rem;border-radius:999px;border:1px solid var(--line);background:rgba(255,255,255,.03)}
.lw-perks i{color:var(--ok);margin-right:6px}

/* ---- v4 additions ---- */
.hero-cta{display:flex;gap:12px;flex-wrap:wrap;margin-top:28px}
.hero-cta .btn{padding:.95rem 1.5rem;font-size:.95rem;border-radius:16px}
.hero-note{display:flex;gap:16px;flex-wrap:wrap;margin-top:18px;font-size:.78rem;color:var(--muted)}
.hero-note span i{color:var(--ok);margin-right:6px}
.hero::before{content:"";position:absolute;right:-8%;top:0;width:560px;height:560px;border-radius:50%;background:radial-gradient(circle,rgba(217,70,239,.22),transparent 65%);filter:blur(10px);pointer-events:none;z-index:-1}
.nav-auth{display:flex;gap:8px;align-items:center}
.pay-logos{display:flex;gap:10px;flex-wrap:wrap;justify-content:center;margin-top:22px}
.pay-logos span{display:inline-flex;align-items:center;gap:8px;padding:.5rem .95rem;border-radius:999px;font-size:.78rem;font-weight:700;border:1px solid var(--line);background:rgba(255,255,255,.04)}
.pay-logos i{width:9px;height:9px;border-radius:50%}
/* mandatory sign-in modal */
#gate{position:fixed;inset:0;z-index:500;display:none;align-items:center;justify-content:center;padding:16px;overflow-y:auto;background:rgba(6,9,15,.78);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px)}
#gate.on{display:flex;animation:fade .25s}
#gate .gbox{width:100%;max-width:440px;margin:auto;padding:2rem 1.8rem 1.6rem;border-radius:30px;position:relative;background:linear-gradient(170deg,rgba(24,30,44,.98),rgba(12,16,25,.99));border:1px solid var(--line-2);box-shadow:0 40px 120px rgba(0,0,0,.75),0 0 90px rgba(139,92,246,.22);animation:pop .35s cubic-bezier(.2,.9,.3,1.2)}
#gate .gx{position:absolute;right:14px;top:14px;width:34px;height:34px;border-radius:11px}
#gate .glock{width:56px;height:56px;border-radius:19px;margin:0 auto 10px;display:grid;place-items:center;font-size:1.4rem;color:#1e1033;background:var(--grad);box-shadow:0 0 40px rgba(139,92,246,.55)}
#gate .gbox{max-height:calc(100vh - 20px);max-height:calc(100dvh - 20px);overflow-y:auto}
@media(max-height:820px),(max-width:480px){ #gate{padding:10px}#gate .gbox{padding:1rem 1rem .9rem;border-radius:24px}#gate .glock,#gate .gsub{display:none}#gate .ghead{margin-bottom:.6rem!important}#gate .ghead h3{font-size:1.05rem;padding:0 28px}#gate .gx{right:10px;top:10px}}
.acct-stat{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin-top:18px}
.acct-stat div{padding:12px 14px;border-radius:16px;background:rgba(255,255,255,.05);border:1px solid var(--line)}
.acct-stat b{display:block;font-size:1.05rem}.acct-stat span{font-size:.68rem;color:rgba(221,208,255,.75);text-transform:uppercase;letter-spacing:.07em}
@media(max-width:560px){.acct-stat{grid-template-columns:1fr 1fr}.acct-stat div:last-child{grid-column:1/-1}.nav-auth .hide-m{display:none}}
</style>
</head>
<body>
<header class="topbar">
  <div class="in">
    <a href="/" class="flex items-center gap2">
      <span class="mark"><i class="fas fa-cloud"></i></span>
      <div><div class="logo">{{ site.brand }}</div><div class="tiny muted">{{ site.tagline }}</div></div>
    </a>
    <nav class="nav-links">
      <a href="#features">Features</a><a href="#how">How it works</a><a href="#pricing">Pricing</a><a href="#wallet">Wallet</a><a href="#faq">FAQ</a>
    </nav>
    <div class="flex items-center gap1 nav-cta">
      {% if acct %}
      <a href="/dashboard#/wallet" class="acct-chip" title="Wallet balance">{% if acct.picture %}<img class="av" src="{{ acct.picture }}" alt="" referrerpolicy="no-referrer">{% else %}<span class="av">{{ (acct.name or 'U')[:1]|upper }}</span>{% endif %}<span>{{ wset.currency }}{{ '%.2f'|format(acct.balance) }}</span></a>
      <a href="/dashboard" class="dash-btn" title="Open your hosting dashboard"><i class="fas fa-gauge-high"></i><span class="lbl">Dashboard</span><i class="fas fa-arrow-right"></i></a>
      <a href="/logout" class="btn btn-sm hide-m"><i class="fas fa-right-from-bracket"></i> Logout</a>
      {% else %}
      <div class="nav-auth">
        <a href="/login" class="btn btn-sm hide-m" data-gate="login"><i class="fas fa-right-to-bracket"></i> Log in</a>
        <a href="/login?tab=signup" class="dash-btn" data-gate="signup"><i class="fas fa-user-plus"></i><span class="lbl">Sign up</span></a>
      </div>
      {% endif %}
      <button class="iconbtn burger" onclick="document.getElementById('mnav').classList.toggle('open')" aria-label="Menu"><i class="fas fa-bars"></i></button>
    </div>
  </div>
  <div class="mobile-nav" id="mnav"><a href="#features">Features</a><a href="#how">How it works</a><a href="#pricing">Pricing</a><a href="#wallet">Wallet</a><a href="#faq">FAQ</a>{% if acct %}<a href="/dashboard">Dashboard</a><a href="/logout">Logout</a>{% else %}<a href="/login">Log in</a><a href="/login?tab=signup">Sign up</a>{% endif %}</div>
</header>

{% if not acct %}
<div class="gate-banner">
  <div class="gate-banner-in">
    <div class="gate-banner-txt"><i class="fas fa-lock"></i> ড্যাশবোর্ড, ওয়ালেট ও প্ল্যান ব্যবহার করতে আগে সাইন আপ বা লগ ইন করুন।</div>
    <a href="/login?tab=signup" class="btn btn-sm btn-primary gate-banner-btn" data-gate="signup"><i class="fas fa-user-plus"></i> Sign up free</a>
  </div>
</div>
{% endif %}

<!-- ============ HERO ============ -->
<section class="hero">
  <div class="container hero-grid">
    <div>
      <span class="eyebrow"><span class="dot"></span> Multi-server hosting · Wallet · Instant plans</span>
      <h1 class="hero-title gtext">{{ site.hero_title }}</h1>
      <p class="hero-sub">{{ site.hero_sub }}</p>
      <div class="hero-cta">
        {% if acct %}
        <a href="/dashboard" class="btn btn-primary"><i class="fas fa-gauge-high"></i> Open dashboard</a>
        <a href="/dashboard#/plans" class="btn"><i class="fas fa-crown"></i> Buy a plan</a>
        {% else %}
        <a href="/login?tab=signup" class="btn btn-primary" data-gate="signup"><i class="fas fa-rocket"></i> Get started free</a>
        <a href="/login" class="btn" data-gate="login"><i class="fas fa-right-to-bracket"></i> Log in</a>
        {% endif %}
      </div>
      <div class="hero-note"><span><i class="fas fa-check"></i>No credit card</span><span><i class="fas fa-check"></i>bKash · Nagad · Rocket</span><span><i class="fas fa-check"></i>Activate in seconds</span></div>
      <div class="stats">
        {% for s in site.stats %}<div><div class="v gtext">{{ s.value }}</div><div class="l">{{ s.label }}</div></div>{% endfor %}
      </div>
    </div>

    <div class="hero-visual">
      <div class="mock">
        <div class="bar-top"><i style="background:#fb7185"></i><i style="background:#d946ef"></i><i style="background:#4ade80"></i><span>dashboard · 3 / 5 servers running</span></div>
        <div class="body">
          <div class="mrow"><div class="ic"><i class="fab fa-python"></i></div><div><div class="n">main.py</div><div class="s">CPU 4% · 38 MB · 2d 4h</div></div><div class="bar"><i style="width:22%"></i></div><span class="badge b-ok live">Running</span></div>
          <div class="mrow"><div class="ic"><i class="fab fa-python"></i></div><div><div class="n">sales_bot.py</div><div class="s">CPU 9% · 61 MB · 5h 12m</div></div><div class="bar"><i style="width:40%"></i></div><span class="badge b-ok live">Running</span></div>
          <div class="mrow"><div class="ic"><i class="fab fa-node-js"></i></div><div><div class="n">api/server.js</div><div class="s">CPU 2% · 74 MB · 41m</div></div><div class="bar"><i style="width:15%"></i></div><span class="badge b-ok live">Running</span></div>
          <div class="mterm"><span class="g">[09:41:02]</span> Run: python main.py<br><span class="g">[09:41:03]</span> Bot is running on {{ site.brand }}<br><span class="g">[09:41:13]</span> Heartbeat #1 | Server active<br><span class="g">[09:41:23]</span> Heartbeat #2 | Server active<br>$ <span class="c"></span></div>
        </div>
      </div>
      <div class="float f-top"><i class="fas fa-bolt"></i> Instant deploy</div>
      <div class="float f-bot"><i class="fas fa-shield-halved"></i> Auto-restart on crash</div>
    </div>
  </div>
</section>

<!-- ============ FEATURES ============ -->
<section class="sec" id="features">
  <div class="container">
    <div class="sec-head reveal"><h2>Everything to <span class="gtext">run your bots</span></h2><p>A premium control panel built for Telegram, Discord and web bots — simple on the surface, powerful underneath.</p></div>
    <div class="grid cols-3">
      <div class="card feat lift reveal"><div class="fi"><i class="fas fa-user-shield"></i></div><h3>Private account</h3><p>Sign up with email &amp; password or Google. Your dashboard, wallet and servers are locked behind your login.</p></div>
      <div class="card feat lift reveal"><div class="fi"><i class="fas fa-wallet"></i></div><h3>Wallet &amp; add money</h3><p>Top up by online payment or manual bKash / Nagad / Rocket, then buy or renew plans in one tap.</p></div>
      <div class="card feat lift reveal"><div class="fi"><i class="fas fa-layer-group"></i></div><h3>Multiple servers</h3><p>Create several servers in one dashboard and run them side by side — as many as your plan allows.</p></div>
      <div class="card feat lift reveal"><div class="fi"><i class="fas fa-terminal"></i></div><h3>Live web console</h3><p>Stream the output of every file in real time and run quick shell commands from your browser.</p></div>
      <div class="card feat lift reveal"><div class="fi"><i class="fas fa-folder-open"></i></div><h3>File manager &amp; editor</h3><p>Upload, edit, rename and download files. Drag &amp; drop, ZIP extraction and a built-in code editor.</p></div>
      <div class="card feat lift reveal"><div class="fi"><i class="fab fa-github"></i></div><h3>GitHub deploy</h3><p>Paste a repository link (public or private) and deploy your project in one click.</p></div>
      <div class="card feat lift reveal"><div class="fi"><i class="fas fa-bell"></i></div><h3>Smart notifications</h3><p>Get notified when a payment is approved, a plan activates, or the team posts an announcement.</p></div>
      <div class="card feat lift reveal"><div class="fi"><i class="fas fa-gauge-high"></i></div><h3>Limits &amp; auto-restart</h3><p>Live CPU, RAM and disk meters with fair limits — and automatic recovery if a bot crashes.</p></div>
      <div class="card feat lift reveal"><div class="fi"><i class="fas fa-user-plus"></i></div><h3>Refer &amp; earn</h3><p>Share your link — every friend who joins puts a bonus straight into your wallet.</p></div>
    </div>
  </div>
</section>

<!-- ============ HOW ============ -->
<section class="sec" id="how" style="padding-top:20px">
  <div class="container">
    <div class="sec-head reveal"><h2>Live in <span class="gtext">three steps</span></h2></div>
    <div class="steps">
      <div class="card step reveal"><h3 style="margin-bottom:6px">Create your account</h3><p class="small muted">Sign up in seconds with email &amp; password or Google. It's free.</p></div>
      <div class="card step reveal"><h3 style="margin-bottom:6px">Add money &amp; pick a plan</h3><p class="small muted">Top up your wallet, then buy a plan from your wallet balance, online, or manually.</p></div>
      <div class="card step reveal"><h3 style="margin-bottom:6px">Create &amp; start</h3><p class="small muted">Create a server, upload your files or deploy from GitHub, then press Start.</p></div>
    </div>
  </div>
</section>

<!-- ============ WALLET / ACCOUNT ============ -->
<section class="sec" id="wallet" style="padding-top:20px">
  <div class="container" style="max-width:1000px">
    {% if acct %}
    <div class="sec-head reveal"><h2>Your <span class="gtext">wallet</span></h2><p>Add money, redeem codes and buy plans from your dashboard.</p></div>
    <div class="lw-hero reveal">
      <div class="lw-top">
        {% if acct.picture %}<img class="av" src="{{ acct.picture }}" alt="" referrerpolicy="no-referrer">{% else %}<span class="av">{{ (acct.name or 'U')[:1]|upper }}</span>{% endif %}
        <div style="min-width:0"><b>{{ acct.name }}</b><span>{{ acct.email or 'Signed in with a registration code' }}</span></div>
      </div>
      <div class="lw-amt"><span class="cur">{{ wset.currency }}</span><span>{{ '%.2f'|format(acct.balance) }}</span></div>
      <div class="lw-sub">{% if acct.active %}<i class="fas fa-circle-check" style="color:#86efac"></i> {{ acct.plan }} plan active{% if acct.days_left is not none %} · {{ acct.days_left }} day(s) left{% endif %}{% else %}<i class="fas fa-circle-info" style="color:#f0abfc"></i> No active plan yet — add money or pick a plan below.{% endif %}</div>
      <div class="flex gap2 wrap mt2">
        <a href="/dashboard#/wallet" class="btn btn-primary"><i class="fas fa-plus"></i> Add money</a>
        <a href="/dashboard#/plans" class="btn"><i class="fas fa-crown"></i> Buy a plan</a>
        <a href="/dashboard" class="btn"><i class="fas fa-gauge-high"></i> Dashboard</a>
      </div>
      {% if refset.enabled and refset.reward > 0 %}<div class="lw-ref"><i class="fas fa-user-plus" style="color:#86efac"></i><code id="lwRef">{{ acct.ref_link }}</code><button class="btn btn-sm" onclick="FX.copy(document.getElementById('lwRef').textContent,'Referral link copied')"><i class="fas fa-copy"></i> Copy</button></div>
      <div class="tiny" style="margin-top:6px;color:rgba(221,208,255,.7)">Earn {{ wset.currency }}{{ '%g'|format(refset.reward) }} for every friend who joins with your link.</div>{% endif %}
    </div>
    {% else %}
    <div class="sec-head reveal"><h2>Sign up &amp; <span class="gtext">get your wallet</span></h2><p>Create a free account to add money, redeem codes and buy plans.</p></div>
    <div class="card lw-signup reveal" style="max-width:600px;margin:0 auto">
      <div class="gi"><i class="fas fa-wallet"></i></div>
      <h3 style="font-size:1.25rem;font-weight:800">Your wallet is one signup away</h3>
      <p class="small muted mt1">Top up with online payment or manual bKash / Nagad / Rocket and pay for any plan instantly.</p>
      <div class="pay-logos"><span><i style="background:#e2136e"></i>bKash</span><span><i style="background:#f6921e"></i>Nagad</span><span><i style="background:#8c3494"></i>Rocket</span><span><i style="background:#8b5cf6"></i>Online pay</span></div>
      <div class="flex gap2 justify-center wrap mt3">
        <a href="/login?tab=signup" class="btn btn-primary" data-gate="signup" style="padding:.85rem 1.4rem"><i class="fas fa-user-plus"></i> Create account</a>
        <a href="/login" class="btn" data-gate="login" style="padding:.85rem 1.4rem"><i class="fas fa-right-to-bracket"></i> Log in</a>
      </div>
    </div>
    {% endif %}
  </div>
</section>

<!-- ============ PRICING ============ -->
{% if site.plans %}
<section class="sec" id="pricing" style="padding-top:20px">
  <div class="container" style="max-width:1100px">
    <div class="sec-head reveal"><h2>Simple <span class="gtext">pricing</span></h2><p>Start free, upgrade when you grow. Pay from your wallet, online, or manually.</p></div>
    <div class="grid cols-3" style="align-items:stretch">
      {% for p in site.plans %}
      <div class="card price lift reveal {% if p.featured %}hot{% endif %}">
        {% if p.featured %}<div class="ribbon">MOST POPULAR</div>{% endif %}
        <div style="font-size:2rem">{{ p.icon }}</div>
        <h3 style="font-size:1.15rem;font-weight:700;margin-top:4px">{{ p.name }}</h3>
        <div class="small muted">{{ p.sub }}</div>
        <div class="amt gtext">{{ p.price }}</div>
        <ul>{% for f in p.features %}<li><i class="fas fa-check"></i>{{ f }}</li>{% endfor %}</ul>
        {% if (p.amount and p.amount > 0) or p.free %}
        <a class="btn {% if p.featured %}btn-primary{% endif %} btn-block" href="/dashboard#/plans?buy={{ p.name|urlencode }}" data-gate="signup"><i class="fas fa-bolt"></i> {{ p.cta or 'Get started' }}</a>
        {% else %}
        <a class="btn {% if p.featured %}btn-primary{% endif %} btn-block" {% if p.link %}href="{{ p.link }}" target="_blank" rel="noopener"{% else %}href="/dashboard#/plans"{% endif %} data-gate="signup">{{ p.cta }}</a>
        {% endif %}
      </div>
      {% endfor %}
    </div>
  </div>
</section>
{% endif %}

<!-- ============ FAQ ============ -->
<section class="sec" id="faq" style="padding-top:20px">
  <div class="container" style="max-width:760px">
    <div class="sec-head reveal"><h2>Questions? <span class="gtext">Answered.</span></h2></div>
    <div class="reveal">
      <details class="faq"><summary>How do I get started? <i class="fas fa-plus"></i></summary><p>Create a free account with your email (or Google), add money to your wallet and choose a plan. Your dashboard opens right after you log in.</p></details>
      <details class="faq"><summary>How can I add money? <i class="fas fa-plus"></i></summary><p>From the Wallet page: pay online, send money manually by bKash / Nagad / Rocket and submit the Transaction ID, or redeem a gift code.</p></details>
      <details class="faq"><summary>How many servers can I run? <i class="fas fa-plus"></i></summary><p>It depends on your plan. Every server has its own files, console and auto-restart.</p></details>
      <details class="faq"><summary>What happens when my plan expires? <i class="fas fa-plus"></i></summary><p>Running servers are stopped until you renew. Your files stay stored and you can renew from your wallet in one tap.</p></details>
      <details class="faq"><summary>Which languages are supported? <i class="fas fa-plus"></i></summary><p>Python (.py) with automatic pip installs. Node.js (.js) and shell scripts (.sh) can run too when available on the server.</p></details>
    </div>
  </div>
</section>

<section style="padding:0 0 30px">
  <div class="container"><div class="cta reveal">
    <h2 style="font-size:clamp(1.6rem,3.4vw,2.3rem);font-weight:800">Ready to <span class="gtext">launch your bot?</span></h2>
    <p class="muted mt1">Create your account and be online in under a minute.</p>
    <div class="flex gap2 justify-center wrap mt3">
      {% if acct %}<a href="/dashboard" class="btn btn-primary" style="padding:.9rem 1.6rem"><i class="fas fa-gauge-high"></i> Open dashboard</a>
      {% else %}<a href="/login?tab=signup" class="btn btn-primary" data-gate="signup" style="padding:.9rem 1.6rem"><i class="fas fa-rocket"></i> Get started free</a>{% endif %}
      {% if site.links.support %}<a href="{{ site.links.support }}" target="_blank" rel="noopener" class="btn" style="padding:.9rem 1.6rem"><i class="fab fa-telegram"></i> Contact us</a>{% endif %}
    </div>
  </div></div>
</section>

<footer>
  <div class="container foot flex justify-between wrap gap3 items-center">
    <div class="flex items-center gap2"><span class="mark" style="width:34px;height:34px;border-radius:11px;font-size:.85rem"><i class="fas fa-cloud"></i></span><div><div class="logo" style="font-size:.9rem">{{ site.brand }}</div><div class="tiny faint">© <span id="yr"></span> All rights reserved. · UI v4</div></div></div>
    <div class="flex gap3 wrap small">
      {% if site.links.bot %}<a href="{{ site.links.bot }}" target="_blank" rel="noopener">Telegram Bot</a>{% endif %}
      {% if site.links.support %}<a href="{{ site.links.support }}" target="_blank" rel="noopener">Support</a>{% endif %}
      {% if site.links.channel %}<a href="{{ site.links.channel }}" target="_blank" rel="noopener">Channel</a>{% endif %}
      {% if site.links.group %}<a href="{{ site.links.group }}" target="_blank" rel="noopener">Group</a>{% endif %}
    </div>
  </div>
</footer>

{% if not acct %}
<!-- ============ MANDATORY SIGN-IN GATE ============ -->
<div id="gate" role="dialog" aria-modal="true" aria-label="Log in or sign up">
  <div class="gbox">
    <button class="iconbtn gx" id="gateX" aria-label="Close"><i class="fas fa-xmark"></i></button>
    <div class="center ghead" style="margin-bottom:1.1rem">
      <div class="glock"><i class="fas fa-lock"></i></div>
      <h3 style="font-size:1.2rem;font-weight:800">Sign up or log in to continue</h3>
      <p class="small muted mt1 gsub">You need an account to open the dashboard, add money or buy a plan.</p>
    </div>
    {% include '_auth.html' %}
  </div>
</div>
{% endif %}

<script>
document.getElementById('yr').textContent = new Date().getFullYear();
(function(){
  const io = 'IntersectionObserver' in window ? new IntersectionObserver(es => es.forEach(e => { if (e.isIntersecting) { e.target.classList.add('in'); io.unobserve(e.target); } }), {threshold:.12}) : null;
  document.querySelectorAll('.reveal').forEach((n, i) => { n.style.transitionDelay = (i % 3) * 80 + 'ms'; io ? io.observe(n) : n.classList.add('in'); });
})();
{% if not acct %}
/* ---- every click asks the visitor to sign up / log in ---- */
(function(){
  const gate = document.getElementById('gate');
  let ready = false;
  function open(tab){
    if (!ready) { FXAuth.init({tab: tab || 'signup', focus: false}); ready = true; } else if (tab) FXAuth.set(tab);
    gate.classList.add('on'); document.body.style.overflow = 'hidden';
  }
  function close(){ gate.classList.remove('on'); document.body.style.overflow = ''; }
  document.getElementById('gateX').addEventListener('click', e => { e.stopPropagation(); close(); });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
  document.addEventListener('click', e => {
    if (e.target.closest('#gate .gbox')) return;
    if (e.target.closest('#gate')) { e.preventDefault(); close(); return; }       // click on the dim backdrop = close
    if (e.target.closest('.burger, .mobile-nav.open > a[href^="#"]') && !e.target.closest('a')) return;
    e.preventDefault(); e.stopPropagation();
    const g = e.target.closest('[data-gate]');
    open(g ? g.dataset.gate : 'signup');
  }, true);
  setTimeout(() => open('signup'), 1100);        // greet every signed-out visitor with the sign-up box
})();
{% endif %}
const q0 = new URLSearchParams(location.search);
if (q0.get('need') === 'plan') { setTimeout(() => FX.toast('Buy a plan first to open your servers.', 'warning', 4500), 400); history.replaceState(null, '', location.pathname + location.hash); }
</script>
</body>
</html>
''',
    'login.html': r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="robots" content="noindex,nofollow">
<title>Log in or sign up | {{ site.brand }}</title>
{% include '_theme.html' %}
<style>
.auth-shell{min-height:100vh;display:grid;grid-template-columns:1.05fr .95fr;align-items:stretch}
.auth-side{position:relative;padding:48px 56px;display:flex;flex-direction:column;justify-content:space-between;overflow:hidden;
  background:radial-gradient(60rem 40rem at 0% 0%,rgba(217,70,239,.28),transparent 60%),radial-gradient(50rem 40rem at 100% 100%,rgba(244,63,94,.3),transparent 60%),linear-gradient(160deg,#2a1a3d,#0b0f17 70%);
  border-right:1px solid var(--line-2)}
.auth-side::after{content:"";position:absolute;inset:0;background-image:linear-gradient(rgba(167,139,250,.06) 1px,transparent 1px),linear-gradient(90deg,rgba(167,139,250,.06) 1px,transparent 1px);background-size:46px 46px;-webkit-mask-image:radial-gradient(ellipse at 30% 30%,#000,transparent 75%);mask-image:radial-gradient(ellipse at 30% 30%,#000,transparent 75%);pointer-events:none}
.auth-side>*{position:relative;z-index:1}
.auth-side h2{font-size:clamp(1.8rem,3.2vw,2.8rem);font-weight:800;line-height:1.12;letter-spacing:-.02em;margin:34px 0 14px}
.auth-side .lead{color:var(--muted);max-width:460px;line-height:1.75}
.side-list{display:grid;gap:14px;margin-top:34px;max-width:440px}
.side-list div{display:flex;gap:14px;align-items:center;padding:14px 16px;border-radius:18px;background:rgba(255,255,255,.04);border:1px solid var(--line);font-size:.86rem}
.side-list i{width:38px;height:38px;border-radius:12px;display:grid;place-items:center;flex:none;color:var(--ice);background:linear-gradient(145deg,rgba(217,70,239,.25),rgba(244,63,94,.15))}
.side-list b{display:block;font-size:.9rem}.side-list span{color:var(--muted);font-size:.76rem}
.auth-main{display:flex;align-items:center;justify-content:center;padding:32px 22px}
.auth-card{width:100%;max-width:440px;padding:2.2rem 2rem;border-radius:32px;position:relative;
  background:linear-gradient(160deg,rgba(255,255,255,.09),rgba(255,255,255,.02));-webkit-backdrop-filter:blur(28px);backdrop-filter:blur(28px);
  border:1px solid var(--line-2);box-shadow:0 40px 110px rgba(0,0,0,.7),0 0 90px rgba(139,92,246,.16),inset 0 1px 0 rgba(255,255,255,.12)}
@media(max-height:820px),(max-width:480px){.auth-main{padding:12px}.auth-card{padding:1rem 1rem .8rem;border-radius:24px}.auth-card .mark,.auth-card .muted.small.mt1{display:none}.auth-card>.center{margin-bottom:.6rem!important}.auth-card>.sep{margin:10px 0}}
@media(max-width:900px){.auth-shell{grid-template-columns:1fr}.auth-side{display:none}.auth-card{padding:1.8rem 1.3rem}}
</style>
</head>
<body>
<div class="auth-shell">
  <aside class="auth-side">
    <a href="/" class="flex items-center gap2"><span class="mark"><i class="fas fa-cloud"></i></span><div><div class="logo">{{ site.brand }}</div><div class="tiny muted">{{ site.tagline }}</div></div></a>
    <div>
      <span class="chip"><i class="fas fa-shield-halved"></i> Secure account · Private dashboard</span>
      <h2 class="gtext">Your bots deserve a premium home.</h2>
      <p class="lead">Create an account to unlock your wallet, buy a plan in seconds and launch servers with a live console, file manager and one-click GitHub deploy.</p>
      <div class="side-list">
        <div><i class="fas fa-wallet"></i><p><b>Wallet &amp; add money</b><span>bKash, Nagad, Rocket or online payment</span></p></div>
        <div><i class="fas fa-bolt"></i><p><b>Instant activation</b><span>Pay from wallet — plan starts immediately</span></p></div>
        <div><i class="fas fa-gift"></i><p><b>Refer &amp; earn</b><span>Get wallet bonus for every friend</span></p></div>
      </div>
    </div>
    <div class="tiny faint">© <span id="yr"></span> {{ site.brand }}</div>
  </aside>
  <main class="auth-main">
    <div class="auth-card rise">
      <div class="center" style="margin-bottom:1.4rem">
        <div class="mark" style="width:60px;height:60px;border-radius:20px;font-size:1.5rem;margin:0 auto 12px"><i class="fas fa-cloud"></i></div>
        <div class="logo" style="font-size:1.25rem">{{ site.brand }}</div>
        <p class="muted small mt1">Log in or create an account to continue</p>
      </div>
      {% if error %}<div class="alert bad"><i class="fas fa-triangle-exclamation"></i><span>{{ error }}</span></div>{% endif %}
      {% include '_auth.html' %}
      <div class="sep"></div>
      <div class="flex justify-between items-center small muted wrap gap1">
        <a href="/" style="transition:.2s" onmouseover="this.style.color='#e879f9'" onmouseout="this.style.color=''"><i class="fas fa-arrow-left"></i> Home</a>
        {% if site.links.support %}<a href="{{ site.links.support }}" target="_blank" rel="noopener" style="transition:.2s" onmouseover="this.style.color='#e879f9'" onmouseout="this.style.color=''">Need help? <b style="color:var(--ice)">Contact us</b></a>{% endif %}
      </div>
    </div>
  </main>
</div>
<script>
document.getElementById('yr').textContent=new Date().getFullYear();
FXAuth.init({tab:{{ (tab or 'login')|tojson }}==='signup'?'signup':'login',focus:true,code:{{ (code or '')|tojson }}});
</script>
</body>
</html>
''',
    'payment.html': r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{{ site.brand }} - Payment</title>
{% include '_theme.html' %}
</head>
<body>
<div class="auth-wrap">
  <div class="auth rise center">
    {% if state == 'success' %}
      <div class="mark" style="width:70px;height:70px;border-radius:24px;font-size:1.7rem;margin:0 auto 16px;background:linear-gradient(135deg,#e879f9,#7c3aed);color:#fff"><i class="fas fa-circle-check"></i></div>
      <h1 style="font-size:1.4rem">{% if payment.kind == 'topup' %}Money added to your wallet{% elif free %}Free plan activated{% else %}Payment successful{% endif %}</h1>
      {% if payment.kind == 'topup' %}<p class="muted small mt2"><b>৳{{ payment.amount }}</b> has been added to your wallet balance.</p>{% else %}<p class="muted small mt2">Your <b>{{ payment.plan_name }}</b> plan is now active.</p>{% endif %}
      {% if payment.code %}
      <p class="small muted mt2">Your registration code — save it, you will need it to sign in:</p>
      <div class="codebox mb1" style="justify-content:center"><code id="payCode">{{ payment.code }}</code><button class="btn btn-xs" onclick="FX.copy(document.getElementById('payCode').textContent)"><i class="fas fa-copy"></i></button></div>
      {% endif %}
      <div class="flex gap2 justify-center wrap mt3">
        {% if payment.kind == 'topup' %}
        <a href="/#wallet" class="btn btn-primary"><i class="fas fa-wallet"></i> Back to wallet</a>
        <a href="/dashboard" class="btn"><i class="fas fa-gauge"></i> Dashboard</a>
        {% else %}
        <a href="/login" class="btn btn-primary"><i class="fas fa-key"></i> Go to sign in</a>
        <a href="/dashboard" class="btn"><i class="fas fa-gauge"></i> Dashboard</a>
        {% endif %}
      </div>
    {% elif state == 'pending' %}
      <div class="mark" style="width:70px;height:70px;border-radius:24px;font-size:1.7rem;margin:0 auto 16px;background:linear-gradient(135deg,#f0abfc,#c026d3)"><i class="fas fa-hourglass-half"></i></div>
      <h1 style="font-size:1.4rem">Payment not confirmed yet</h1>
      <p class="muted small mt2">We could not confirm this payment yet. If money was deducted, it is usually confirmed within a few minutes — refresh this page, or contact support with your reference below.</p>
      {% if payment %}<p class="tiny faint mt2">Reference: <span class="mono">{{ payment.trx_id }}</span></p>{% endif %}
      <div class="flex gap2 justify-center wrap mt3">
        <a href="{{ request.url }}" class="btn btn-primary"><i class="fas fa-rotate"></i> Check again</a>
        {% if site.links.support %}<a href="{{ site.links.support }}" target="_blank" rel="noopener" class="btn"><i class="fab fa-telegram"></i> Support</a>{% endif %}
      </div>
    {% else %}
      <div class="mark" style="width:70px;height:70px;border-radius:24px;font-size:1.7rem;margin:0 auto 16px;background:linear-gradient(135deg,#fb7185,#e11d48);color:#fff"><i class="fas fa-triangle-exclamation"></i></div>
      <h1 style="font-size:1.4rem">Payment could not be completed</h1>
      <p class="muted small mt2">{{ message or 'Something went wrong with this payment.' }}</p>
      <div class="flex gap2 justify-center wrap mt3">
        <a href="/#pricing" class="btn btn-primary"><i class="fas fa-rotate"></i> Try again</a>
        {% if site.links.support %}<a href="{{ site.links.support }}" target="_blank" rel="noopener" class="btn"><i class="fab fa-telegram"></i> Support</a>{% endif %}
      </div>
    {% endif %}
  </div>
</div>
</body>
</html>
''',
}
from jinja2 import DictLoader as _DictLoader
app.jinja_loader = _DictLoader(EMBEDDED_TEMPLATES)
app.config['MAX_CONTENT_LENGTH'] = 50 * MB
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=7)
app.config['JSON_AS_ASCII'] = False
app.config['TEMPLATES_AUTO_RELOAD'] = True   # always use the newest template files
app.jinja_env.auto_reload = True


BUILD = 'B11'


@app.route('/healthz')
def healthz():
    return 'FLEXX CLOUD build ' + BUILD + ' OK', 200, {'Content-Type': 'text/plain; charset=utf-8'}


def _is_local():
    return (request.remote_addr or '') in ('127.0.0.1', '::1', 'localhost')


def _handle_crash(e):
    tb = traceback.format_exc()
    LOG.error('Unhandled exception on %s %s:\n%s', request.method, request.path, tb)
    try:
        print('\n[FLEXX ERROR] %s %s\n%s' % (request.method, request.path, tb), file=sys.stderr, flush=True)
    except Exception:
        pass
    if request.path.startswith(('/api/', '/flexx/api/')):
        return jsonify(status='error', msg='Server error - check error.log'), 500
    if _is_local():
        import html as _h
        return ('<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<body style="font-family:sans-serif;padding:12px"><h3>FLEXX ' + BUILD + ' - error details</h3>'
                '<p>Send this text to your developer:</p>'
                '<pre style="white-space:pre-wrap;word-break:break-word;font-size:12px;background:#f3f3f3;padding:10px">'
                + _h.escape(request.method + ' ' + request.path + '\n' + tb[-3500:]) + '</pre></body>'), 500
    for site in (None, DEFAULT_SITE):
        try:
            return render_template('error.html', site=site if site else get_site(), error_type='500'), 500
        except Exception:
            continue
    return 'Internal Server Error - see error.log', 500


@app.errorhandler(500)
def internal_error(e):
    return _handle_crash(e)


@app.errorhandler(Exception)
def any_error(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    return _handle_crash(e)


if os.environ.get('FLEXX_TRUST_PROXY') == '1':
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


def _load_secret():
    if os.path.exists(SECRET_FILE):
        with open(SECRET_FILE, 'r', encoding='utf-8') as f:
            key = f.read().strip()
            if key:
                return key
    key = secrets.token_hex(32)
    with open(SECRET_FILE, 'w', encoding='utf-8') as f:
        f.write(key)
    try:
        os.chmod(SECRET_FILE, 0o600)
    except OSError:
        pass
    return key


app.secret_key = _load_secret()

# =====================================================================
#  Data store  (data.json)
# =====================================================================

DATA_LOCK = threading.RLock()

DEFAULT_SITE = {
    'brand': 'FLEXX CLOUD',
    'tagline': 'Premium Bot Hosting',
    'hero_title': 'Host your bots in the cloud. Instantly.',
    'hero_sub': ('Run Python, Node.js and shell scripts 24/7 with a premium dashboard, live console, '
                 'file manager and one-click GitHub deploy. Sign up free, add money to your wallet '
                 'and go live in seconds.'),
    'announcement': '',
    'links': {
        'bot': 'https://t.me/zip_extrctor_bot',
        'support': 'https://t.me/jubayer_codex',
        'channel': 'https://t.me/MOHASIN_API',
        'group': 'https://t.me/jubayer_like_group',
    },
    'stats': [
        {'value': '500+', 'label': 'Active Panels'},
        {'value': '24/7', 'label': 'Uptime'},
        {'value': 'Multi', 'label': 'Servers per plan'},
    ],
    'plans': [
        {'icon': '🆓', 'name': 'Free', 'sub': 'Via Referrals', 'price': '৳0',
         'features': ['5 Referrals Required', '3 Days Validity', '1 server', '1GB RAM / 1GB Disk', '30% CPU Limit'],
         'cta': 'Get Free', 'link': 'https://t.me/zip_extrctor_bot', 'featured': False,
         'amount': 0, 'duration_days': 3, 'max_files': 1, 'ram_mb': 1024, 'disk_mb': 1024, 'cpu_limit': 30},
        {'icon': '⭐', 'name': 'Standard', 'sub': '7 Days Panel', 'price': '৳2',
         'features': ['No Referrals Needed', '7 Days Validity', '3 servers', '1GB RAM / 1GB Disk', '50% CPU Limit'],
         'cta': 'Buy Now', 'link': 'https://t.me/jubayer_codex', 'featured': True,
         'amount': 2, 'duration_days': 7, 'max_files': 3, 'ram_mb': 1024, 'disk_mb': 1024, 'cpu_limit': 50},
        {'icon': '💎', 'name': 'Premium', 'sub': '30 Days Panel', 'price': '৳5',
         'features': ['No Referrals Needed', '30 Days Validity', '10 servers', '2GB RAM / 2GB Disk', '80% CPU Limit'],
         'cta': 'Buy Now', 'link': 'https://t.me/jubayer_codex', 'featured': False,
         'amount': 5, 'duration_days': 30, 'max_files': 10, 'ram_mb': 2048, 'disk_mb': 2048, 'cpu_limit': 80},
    ],
}

DB = {}


def now_iso():
    return datetime.now().isoformat(timespec='seconds')


def parse_dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace(' ', 'T'))
    except ValueError:
        return None


def save_db():
    with DATA_LOCK:
        tmp = DATA_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(DB, f, indent=2, ensure_ascii=False)
        os.replace(tmp, DATA_FILE)


CODE_ALPHABET = ''.join(c for c in string.ascii_uppercase + string.digits if c not in 'O0I1L')


def norm_code(raw):
    c = re.sub(r'[^A-Z0-9]', '', str(raw or '').upper())
    if c.startswith('FLEXX') and len(c) > 8:
        c = c[5:]
    return c


def new_code():
    while True:
        body = ''.join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        code = f'FLEXX-{body[:4]}-{body[4:]}'
        if not any(norm_code(p['code']) == body for p in DB['panels'].values()):
            return code


def new_panel(**kw):
    sid = uuid.uuid4().hex[:8]
    p = {
        'id': sid, 'code': new_code(), 'name': '', 'note': '', 'plan': 'Custom',
        'created': now_iso(), 'expiry': None, 'suspended': False,
        'banned': False, 'ban_reason': '', 'banned_at': None,
        'max_files': 3, 'ram_mb': 512, 'disk_mb': 1024, 'cpu_limit': 80,
        'servers': [], 'last_login': None, 'logins': 0,
        'wallet': 0.0, 'wallet_log': [],
    }
    p.update(kw)
    return p


def _migrate_old_users():
    """Convert the old username/password users.json into code based panels."""
    try:
        with open(OLD_USERS_FILE, 'r', encoding='utf-8') as f:
            old = json.load(f)
    except Exception:
        return 0
    n = 0
    for uname, data in old.items():
        if uname == 'admin' or not isinstance(data, dict):
            continue
        for s in data.get('servers', []) or []:
            if not isinstance(s, dict) or not s.get('server_id'):
                continue
            sid = s['server_id']
            if sid in DB['panels']:
                continue
            ram = parse_mb(s.get('ram', '512MB'), 512)
            disk = parse_mb(s.get('disk', '1GB'), 1024)
            exp = parse_dt(s.get('expiry'))
            main_file = s.get('main_file') or 'main.py'
            p = new_panel(
                id=sid, name=uname, note='Migrated from old login system',
                created=(parse_dt(s.get('created')) or datetime.now()).isoformat(timespec='seconds'),
                expiry=exp.isoformat(timespec='seconds') if exp else None,
                ram_mb=ram, disk_mb=disk, cpu_limit=int(s.get('cpu_limit', 80) or 80),
                max_files=3, plan=str(s.get('type', 'python')).title())
            p.pop('servers', None)
            p['scripts'] = [main_file]
            p['requirements_file'] = s.get('requirements_file') or 'requirements.txt'
            DB['panels'][sid] = p
            n += 1
    return n


def _upgrade_panel(p):
    """Older data (files directly in the panel folder) -> one server folder."""
    if 'servers' in p:
        return
    p['servers'] = []
    d = os.path.join(BOTS_DIR, p['id'])
    items = [x for x in (os.listdir(d) if os.path.isdir(d) else []) if x != '.flexx']
    if items or p.get('scripts'):
        sid = uuid.uuid4().hex[:8]
        dest = os.path.join(d, sid)
        os.makedirs(dest, exist_ok=True)
        for x in items:
            shutil.move(os.path.join(d, x), os.path.join(dest, x))
        main = next((s for s in p.get('scripts', []) if os.path.isfile(os.path.join(dest, *s.split('/')))), 'main.py')
        p['servers'].append({'id': sid, 'name': 'Main server', 'language': 'python', 'main_file': main,
                             'requirements_file': p.get('requirements_file', 'requirements.txt'),
                             'auto_install': bool(p.get('auto_install', True)),
                             'auto_restart': bool(p.get('auto_restart', True)), 'created': now_iso()})
    for k in ('scripts', 'requirements_file', 'auto_install', 'auto_restart'):
        p.pop(k, None)


def init_db():
    global DB
    with DATA_LOCK:
        fresh = not os.path.exists(DATA_FILE)
        if fresh:
            DB = {'settings': {}, 'site': {}, 'panels': {}}
        else:
            try:
                with open(DATA_FILE, 'r', encoding='utf-8') as f:
                    DB = json.load(f)
                if not isinstance(DB, dict):
                    raise ValueError('data.json did not contain an object')
            except (json.JSONDecodeError, ValueError, OSError) as e:
                # Corrupted/truncated data file - don't take the whole site
                # down on every request forever. Back it up and start fresh.
                LOG.error('data.json is corrupted (%s) - backing it up and starting fresh.', e)
                try:
                    shutil.copy2(DATA_FILE, DATA_FILE + f'.corrupt-{int(time.time())}')
                except OSError:
                    pass
                DB = {'settings': {}, 'site': {}, 'panels': {}}
                fresh = True
        for _k in ('settings', 'site', 'panels', 'payments', 'free_claims', 'redeem', 'manual'):
            if not isinstance(DB.get(_k), dict):
                DB[_k] = {}
        DB.setdefault('settings', {})
        DB.setdefault('site', {})
        DB.setdefault('panels', {})
        DB.setdefault('payments', {})
        if not DB['settings'].get('pin_hash'):
            DB['settings']['pin_hash'] = generate_password_hash(DEFAULT_ADMIN_PIN)
        DB['settings'].setdefault('api_key', '')
        gw = DB['settings'].get('gateway')
        if not isinstance(gw, dict):
            gw = {}
        gw = {'brand_key': str(gw.get('brand_key', '') or ''), 'gateway_url': str(gw.get('gateway_url', '') or ''),
              'verify_url': str(gw.get('verify_url', '') or ''), 'api_url': str(gw.get('api_url', '') or '')}
        # Self-heal: if the saved gateway is empty or clearly broken (e.g. the
        # bare homepage URL pasted in instead of a real endpoint), fall back
        # to the known-working EmonPay defaults so payment links work without
        # any manual re-entry in the admin panel.
        if not gw['brand_key'] or _is_bare_url(gw['gateway_url']) or not gw['verify_url']:
            gw = dict(_GATEWAY_DEFAULTS)
        DB['settings']['gateway'] = gw
        DB.setdefault('free_claims', {})
        DB.setdefault('redeem', {})
        if 'registration code' in str(DB['site'].get('hero_sub', '')):
            DB['site'].pop('hero_sub', None)      # old wording -> use the new default text
        if not DB['settings'].get('bdt_migrated'):
            _w = DB['settings'].get('wallet')
            if isinstance(_w, dict) and str(_w.get('currency') or '$').strip() in ('$', 'USD'):
                _w['currency'] = '৳'
            _pl = DB['site'].get('plans') if isinstance(DB.get('site'), dict) else None
            for _p in (_pl if isinstance(_pl, list) else []):
                if isinstance(_p, dict) and str(_p.get('price', '')).strip().startswith('$'):
                    _p['price'] = '৳' + str(_p['price']).strip()[1:]
            DB['settings']['bdt_migrated'] = True
        migrated = 0
        if fresh and os.path.exists(OLD_USERS_FILE):
            migrated = _migrate_old_users()
            try:
                os.replace(OLD_USERS_FILE, OLD_USERS_FILE + '.migrated')
            except OSError:
                pass
        for _p in DB['panels'].values():
            _upgrade_panel(_p)
        if not isinstance(DB.get('site'), dict):
            DB['site'] = {}
        for _k in ('settings', 'panels', 'payments', 'free_claims'):
            if not isinstance(DB.get(_k), dict):
                DB[_k] = {}
        save_db()
        if migrated:
            print(f'  Migrated {migrated} old panel(s) -> registration codes (see admin panel).')


def get_site():
    site = json.loads(json.dumps(DEFAULT_SITE))
    stored = DB.get('site', {})
    if not isinstance(stored, dict):
        stored = {}
    for k, v in stored.items():
        if k == 'links':
            if isinstance(v, dict):
                site['links'].update({a: b for a, b in v.items() if isinstance(b, str)})
        elif k in ('brand', 'tagline', 'hero_title', 'hero_sub', 'announcement'):
            if isinstance(v, str) and (v.strip() or k in ('announcement',)):
                site[k] = v
        elif k == 'plans':
            if isinstance(v, list) and v:
                site['plans'] = [x for x in v if isinstance(x, dict)] or site['plans']
        elif k == 'stats':
            if isinstance(v, list):
                site['stats'] = [x for x in v if isinstance(x, dict)]
        else:
            site[k] = v
    # Plans saved by older versions may lack the limit fields: fill them from the
    # built-in plan of the same name, and flag free (no-payment) plans.
    defaults = {d['name'].lower(): d for d in DEFAULT_SITE['plans']}

    def _num(v):
        try:
            return float(str(v).strip().replace(',', '').replace('$', '').replace('৳', '')) if v not in (None, '') else 0
        except (TypeError, ValueError):
            return 0

    clean = []
    for pl in site.get('plans', []):
        if not isinstance(pl, dict):
            continue
        try:
            d0 = defaults.get(str(pl.get('name', '')).strip().lower(), {})
            for k in ('amount', 'duration_days', 'max_files', 'ram_mb', 'disk_mb', 'cpu_limit'):
                v = _num(pl.get(k))
                if k != 'amount' and not v and d0.get(k):
                    v = d0[k]
                if k == 'amount' and k not in pl:
                    v = d0.get('amount', 0)
                pl[k] = int(v) if float(v).is_integer() else v
            pl['free'] = (not pl['amount'] > 0) and bool(
                pl['duration_days'] or pl['max_files'] or str(pl.get('name', '')).strip().lower() == 'free')
            if not isinstance(pl.get('features'), list):
                pl['features'] = [x for x in str(pl.get('features') or '').split('\n') if x.strip()]
        except Exception as ex:  # noqa - never let one bad plan take the whole site down
            LOG.error('bad plan data %r: %s', pl, ex)
            pl.setdefault('amount', 0)
            pl['free'] = False
        clean.append(pl)
    site['plans'] = clean
    for st in site.get('stats', []):
        if isinstance(st, dict) and str(st.get('label', '')).strip().lower() == 'files at once':
            st['label'] = 'Servers per plan'
    return site


def parse_mb(val, default):
    """'512MB' | '1GB' | '1024' -> MB"""
    try:
        s = str(val).strip().upper().replace(' ', '')
        m = re.match(r'^(\d+(?:\.\d+)?)(TB|GB|MB|G|M)?$', s)
        if not m:
            return default
        n = float(m.group(1))
        unit = m.group(2) or 'MB'
        mult = {'TB': 1024 * 1024, 'GB': 1024, 'G': 1024, 'MB': 1, 'M': 1}[unit]
        return int(n * mult)
    except Exception:
        return default


def clamp(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(float(v))))
    except (TypeError, ValueError):
        return default


def panel_state(p):
    if p.get('banned'):
        return 'banned'
    if p.get('suspended'):
        return 'suspended'
    exp = parse_dt(p.get('expiry'))
    if exp and datetime.now() > exp:
        return 'expired'
    return 'active'


def days_left(p):
    exp = parse_dt(p.get('expiry'))
    if not exp:
        return None
    secs = (exp - datetime.now()).total_seconds()
    return max(0, int(-(-secs // 86400)))


def get_panel(sid):
    return DB['panels'].get(sid)


def find_panel_by_code(raw):
    n = norm_code(raw)
    if len(n) != 8:
        return None
    found = None
    for p in DB['panels'].values():  # compare all, constant-time per item
        if hmac.compare_digest(norm_code(p['code']), n):
            found = p
    return found


# =====================================================================
#  Paths / files
# =====================================================================

def server_dir(sid):
    d = os.path.join(BOTS_DIR, sid)
    os.makedirs(d, exist_ok=True)
    return d


class PathError(Exception):
    pass


def safe_path(sid, rel):
    """Resolve a user supplied relative path inside the panel directory."""
    root = os.path.realpath(server_dir(sid))
    rel = (rel or '').replace('\\', '/').strip('/')
    p = os.path.realpath(os.path.join(root, rel))
    if p != root and not p.startswith(root + os.sep):
        raise PathError('Invalid path')
    clean = '' if p == root else os.path.relpath(p, root).replace(os.sep, '/')
    if clean == '.flexx' or clean.startswith('.flexx/'):
        raise PathError('Reserved path')
    return p, clean


def clean_name(name):
    name = os.path.basename(str(name or '').replace('\\', '/'))
    name = re.sub(r'[\x00-\x1f]', '', name).strip()
    if name in ('', '.', '..') or name == '.flexx':
        raise PathError('Invalid file name')
    return name[:200]


def dir_size(path, skip_hidden_meta=True):
    total = 0
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if skip_hidden_meta and e.name == '.flexx':
                                continue
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


_DISK_CACHE = {}


def disk_used(sid, fresh=False):
    c = _DISK_CACHE.get(sid)
    if c and not fresh and time.time() - c[0] < 20:
        return c[1]
    size = dir_size(server_dir(sid))
    _DISK_CACHE[sid] = (time.time(), size)
    return size


def quota_ok(panel, extra_bytes=0):
    used = disk_used(panel['id'])            # cached (20s) - a fresh full walk per file made uploads crawl
    return used + extra_bytes <= panel['disk_mb'] * MB, used


def disk_bump(sid, delta):
    c = _DISK_CACHE.get(sid)
    if c:
        _DISK_CACHE[sid] = (c[0], max(0, c[1] + int(delta)))


def create_default_files(sid):
    server_dir(sid)


# =====================================================================
#  Server runner  (every panel owns several servers, each with its own folder)
# =====================================================================

RUN = {}                      # (panel_id, server_id) -> entry
RUN_LOCK = threading.RLock()
ALIVE = ('starting', 'installing', 'running', 'restarting')
RUNNERS = {'.py': [sys.executable, '-u'], '.js': ['node'], '.sh': ['bash']}

STARTERS = {
    'python': ('main.py', '''# FLEXX CLOUD - Python server
import time

print("=" * 40)
print("Server is running on FLEXX CLOUD")
print("=" * 40)

counter = 0
while True:
    counter += 1
    print(f"[{time.strftime('%H:%M:%S')}] Heartbeat #{counter} | Server active")
    time.sleep(10)
'''),
    'node': ('index.js', '''// FLEXX CLOUD - Node.js server
console.log("Server is running on FLEXX CLOUD");
let n = 0;
setInterval(() => console.log(`Heartbeat #${++n} | Server active`), 10000);
'''),
    'shell': ('start.sh', '''#!/bin/bash
echo "Server is running on FLEXX CLOUD"
while true; do
  echo "Heartbeat | $(date +%T)"
  sleep 10
done
'''),
}


def ts():
    return datetime.now().strftime('%I:%M:%S %p')


def get_srv(p, srv_id):
    for s in p.get('servers', []):
        if s['id'] == srv_id:
            return s
    return None


def srv_dir(sid, srv):
    d = os.path.join(server_dir(sid), srv['id'])
    os.makedirs(d, exist_ok=True)
    return d


def sp(p, srv, rel):
    """Resolve a user path INSIDE one server's folder."""
    root = os.path.realpath(srv_dir(p['id'], srv))
    rel = (rel or '').replace('\\', '/').strip('/')
    path = os.path.realpath(os.path.join(root, rel))
    if path != root and not path.startswith(root + os.sep):
        raise PathError('Invalid path')
    clean = '' if path == root else os.path.relpath(path, root).replace(os.sep, '/')
    return path, clean


def log_path(sid, srv_id):
    d = os.path.join(server_dir(sid), '.flexx', 'logs')
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, srv_id + '.log')


def write_log(path, msg):
    try:
        with open(path, 'a', encoding='utf-8') as f:
            f.write(msg + '\n')
    except OSError:
        pass


def kill_tree(proc, grace=1.5):
    if proc is None:
        return
    try:
        parent = psutil.Process(proc.pid)
        procs = parent.children(recursive=True) + [parent]
    except psutil.NoSuchProcess:
        return
    for p in procs:
        try:
            p.terminate()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(procs, timeout=grace)
    for p in alive:
        try:
            p.kill()
        except psutil.Error:
            pass


def alive_entries(sid):
    with RUN_LOCK:
        return {k[1]: e for k, e in RUN.items() if k[0] == sid and e['state'] in ALIVE}


def server_view(srv, e):
    running = bool(e and e['state'] in ALIVE)
    return {
        'id': srv['id'], 'name': srv['name'], 'main_file': srv['main_file'],
        'language': srv.get('language', 'python'), 'created': srv.get('created'),
        'auto_restart': bool(srv.get('auto_restart')), 'auto_install': bool(srv.get('auto_install')),
        'requirements_file': srv.get('requirements_file', ''),
        'state': e['state'] if e else 'stopped',
        'running': running,
        'cpu': round(e.get('cpu', 0.0), 1) if running else 0,
        'ram_mb': round(e.get('rss', 0) / MB, 1) if running else 0,
        'uptime': int(time.time() - e['started']) if running and e.get('started') else 0,
        'restarts': e.get('restarts', 0) if e else 0,
        'exit_code': e.get('exit_code') if e else None,
        'reason': e.get('reason') if e else None,
    }


_PIP_NOT_FOUND_RE = re.compile(
    r'No matching distribution found|Could not find a version that satisfies|from versions: none|'
    r'Invalid requirement|InvalidRequirement|is not a valid|does not appear to be a Python project|'
    r'Expected end or semicolon|Expected package name', re.I)


def _pip_env():
    """Environment for every pip run: works on PEP 668 ('externally-managed') hosts too."""
    env = os.environ.copy()
    for k in list(env):
        if k.startswith('FLEXX_'):
            env.pop(k)
    env['PIP_BREAK_SYSTEM_PACKAGES'] = '1'
    env['PIP_DISABLE_PIP_VERSION_CHECK'] = '1'
    env['PIP_NO_INPUT'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    return env


def _pip_attempt(panel, srv, entry, lp, target, label, extra_args=(), opt_args=()):
    """One pip-install pass. `target` is the pip arguments (['-r', file] or [spec]).
    Returns (ok, output_text)."""
    write_log(lp, f'[{ts()}] Run: pip install {label}')
    out_lines = []
    try:
        ip = subprocess.Popen(
            [sys.executable, '-m', 'pip', 'install', *target, '--disable-pip-version-check',
             '--no-input', '--prefer-binary', '--no-warn-script-location', *opt_args, *extra_args],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            text=True, encoding='utf-8', errors='replace', bufsize=1, cwd=srv_dir(panel['id'], srv),
            env=_pip_env())
        entry['proc'] = ip
        for line in iter(ip.stdout.readline, ''):
            if line.strip():
                out_lines.append(line.rstrip())
                write_log(lp, f'[{ts()}] {line.rstrip()}')
            if entry['stop_req']:
                kill_tree(ip)
                break
        ip.wait()
        entry['proc'] = None
        if entry['stop_req']:
            return False, '\n'.join(out_lines)
        if ip.returncode != 0:
            write_log(lp, f'[{ts()}] pip exited with code {ip.returncode}.')
            return False, '\n'.join(out_lines)
        return True, '\n'.join(out_lines)
    except Exception as ex:  # noqa
        entry['proc'] = None
        write_log(lp, f'[{ts()}] pip error: {ex}')
        return False, str(ex)


def _parse_requirements(req_path):
    """-> (specs, pip_option_args). Comments / blank lines dropped; -r/-c/-e lines ignored."""
    import shlex
    specs, opts = [], []
    try:
        raw = open(req_path, encoding='utf-8-sig', errors='replace').read().splitlines()
    except OSError:
        return specs, opts
    for l in raw:
        l = re.sub(r'(^|\s)#.*$', '', l).strip()
        if not l:
            continue
        if l.startswith('-'):
            low = l.lower()
            if low.startswith(('-r ', '--requirement', '-c ', '--constraint', '-e ', '--editable')):
                continue
            try:
                opts.extend(shlex.split(l))
            except ValueError:
                pass
            continue
        specs.append(l)
    return specs, opts


def _spec_name(spec):
    return re.split(r'[=<>!~\[;@ ]', spec.strip(), 1)[0].strip()


def _req_report_path(panel, srv):
    return os.path.join(BOTS_DIR, panel['id'], '.flexx', f"install_{srv['id']}.json")


def _save_install_report(panel, srv, failed):
    try:
        os.makedirs(os.path.dirname(_req_report_path(panel, srv)), exist_ok=True)
        with open(_req_report_path(panel, srv), 'w', encoding='utf-8') as f:
            json.dump({'time': int(time.time()), 'failed': failed}, f)
    except OSError:
        pass


def _install_requirements(panel, srv, entry, lp):
    """Installs requirements.txt before the server starts. Returns (ok, reason).
    It NEVER blocks the start any more: if one package name is wrong (e.g. a local module that
    was mistaken for a pip package, like 'apistore') the bulk install fails, so every package is
    then installed on its own, the bad ones are skipped + listed under 'View Log', and the script
    still starts."""
    req = (srv.get('requirements_file') or '').strip() or 'requirements.txt'
    try:
        req_path, _ = sp(panel, srv, req)
    except PathError:
        write_log(lp, f'[{ts()}] Invalid requirements path, skipping install.')
        return True, None
    if not os.path.isfile(req_path):
        write_log(lp, f'[{ts()}] {req} not found, skipping install.')
        return True, None
    specs, opts = _parse_requirements(req_path)
    if not specs:
        write_log(lp, f'[{ts()}] {req} is empty, skipping install.')
        return True, None
    import hashlib
    try:
        with open(req_path, 'rb') as _f:
            sig = hashlib.sha1(_f.read() + sys.version.encode()).hexdigest()
    except OSError:
        sig = ''
    stamp_dir = os.path.join(BOTS_DIR, panel['id'], '.flexx')
    stamp = os.path.join(stamp_dir, f"req_{srv['id']}.stamp")

    def save_stamp():
        try:
            os.makedirs(stamp_dir, exist_ok=True)
            with open(stamp, 'w') as _f:
                _f.write(sig)
        except OSError:
            pass

    try:
        if sig and os.path.isfile(stamp) and open(stamp).read().strip() == sig:
            write_log(lp, f'[{ts()}] Requirements unchanged - already installed, starting instantly.')
            return True, None
    except OSError:
        pass
    entry['state'] = 'installing'

    # ---- pass 1: everything in one go (fast path) ----
    # Attempt 1 passes --break-system-packages (PEP 668 hosts); attempt 2 drops it for old pip.
    flags = ('--break-system-packages',)
    out = ''
    for attempt in (1, 2):
        if entry['stop_req']:
            return False, None
        okb, out = _pip_attempt(panel, srv, entry, lp, ['-r', req_path],
                                f'-r {os.path.basename(req_path)} (attempt {attempt}/2)', flags, opts)
        if okb:
            write_log(lp, f'[{ts()}] Requirements installed.')
            _save_install_report(panel, srv, [])
            save_stamp()
            return True, None
        if entry['stop_req']:
            return False, None
        if attempt == 1:
            if 'no such option' in out.lower():
                flags = ()
            elif _PIP_NOT_FOUND_RE.search(out):
                break          # a wrong package name - a 2nd identical try is pointless
            write_log(lp, f'[{ts()}] Retrying install in 3s ...')
            if entry['stop_evt'].wait(3) and entry['stop_req']:
                return False, None
            if 'no such option' in out.lower():
                flags = ()

    # ---- pass 2: one package at a time, so one bad name can't block the rest ----
    write_log(lp, f'[{ts()}] Bulk install failed - installing the packages one by one '
                  f'so a single wrong name cannot block the others ...')
    failed, installed = [], []
    for spec in specs:
        if entry['stop_req']:
            return False, None
        name = _spec_name(spec)
        res, o = False, ''
        for attempt in (1, 2):
            res, o = _pip_attempt(panel, srv, entry, lp, [spec], spec, flags, opts)
            if res or entry['stop_req']:
                break
            if 'no such option' in o.lower():
                flags = ()
                continue
            if _PIP_NOT_FOUND_RE.search(o):
                break
            if entry['stop_evt'].wait(2) and entry['stop_req']:
                return False, None
        if entry['stop_req']:
            return False, None
        if res:
            installed.append(name)
        else:
            kind = 'not_found' if _PIP_NOT_FOUND_RE.search(o) else 'error'
            failed.append({'name': name, 'spec': spec, 'reason': kind,
                           'cmd': f'pip install {spec}' if re.fullmatch(r'[\w.\-\[\]=<>!~,; ]+', spec) else f'pip install "{spec}"'})
            write_log(lp, f'[{ts()}] SKIPPED {spec}: ' + (
                'no such package on PyPI (probably your own local module or a wrong name)' if kind == 'not_found'
                else 'install error (see the log above)'))
    _save_install_report(panel, srv, failed)
    if failed:
        write_log(lp, f'[{ts()}] Could not install: {", ".join(f["name"] for f in failed)}. '
                      f'Starting the script anyway. Tap "View Log" to see the manual install commands.')
        if all(f['reason'] == 'not_found' for f in failed):
            save_stamp()       # permanent misses - don't re-run this whole routine on every restart
    else:
        write_log(lp, f'[{ts()}] Requirements installed.')
        save_stamp()
    return True, None


def _supervise(sid, srv_id, entry):
    lp = log_path(sid, srv_id)
    crashes = []
    try:
        while True:
            panel = get_panel(sid)
            srv = get_srv(panel, srv_id) if panel else None
            if not srv:
                entry['reason'] = 'deleted'
                break
            if entry['stop_req']:
                break
            root = srv_dir(sid, srv)
            main = srv['main_file']
            ext = os.path.splitext(main)[1].lower()
            path = os.path.join(root, *main.split('/'))
            if ext not in RUNNERS or not os.path.isfile(path):
                write_log(lp, f'[{ts()}] Main file not found: {main}')
                entry['state'] = 'crashed'
                entry['reason'] = 'start_failed'
                return

            if srv.get('auto_install'):
                inst_ok, inst_reason = _install_requirements(panel, srv, entry, lp)
                if not inst_ok:
                    if entry['stop_req']:
                        break
                    now = time.time()
                    crashes = [t for t in crashes if now - t < 60] + [now]
                    if not srv.get('auto_restart') or len(crashes) > 3:
                        if srv.get('auto_restart'):
                            write_log(lp, f'[{ts()}] Failing to install too often - auto restart disabled')
                        entry['state'] = 'crashed'
                        entry['reason'] = inst_reason
                        return
                    entry['state'] = 'restarting'
                    entry['restarts'] += 1
                    write_log(lp, f'[{ts()}] Will retry the install in 5s ...')
                    if entry['stop_evt'].wait(5) and entry['stop_req']:
                        break
                    continue

            cmd = RUNNERS[ext] + [path]
            env = os.environ.copy()
            for k in list(env):
                if k.startswith('FLEXX_'):
                    env.pop(k)
            env['PYTHONIOENCODING'] = 'utf-8'
            env['PYTHONUNBUFFERED'] = '1'
            env.setdefault('PYTHONDONTWRITEBYTECODE', '')
            env.pop('PYTHONDONTWRITEBYTECODE', None)
            write_log(lp, f'[{ts()}] Run: {os.path.basename(cmd[0])} {main}')
            kw = {}
            if sys.platform == 'win32':
                kw['creationflags'] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kw['start_new_session'] = True
            try:
                proc = subprocess.Popen(cmd, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, text=True, encoding='utf-8',
                                        errors='replace', bufsize=1, env=env, **kw)
            except Exception as ex:  # noqa
                write_log(lp, f'[{ts()}] Failed to start: {ex}')
                entry['state'] = 'crashed'
                entry['reason'] = 'start_failed'
                return
            entry['proc'] = proc
            entry['pid'] = proc.pid
            entry['state'] = 'running'
            entry['started'] = time.time()
            write_log(lp, f'[{ts()}] Started (PID {proc.pid})')

            def reader(p=proc):
                try:
                    with open(lp, 'a', encoding='utf-8') as f:
                        for line in iter(p.stdout.readline, ''):
                            line = line.rstrip('\r\n')
                            if line:
                                f.write(f'[{ts()}] {line}\n')
                                f.flush()
                except Exception:
                    pass
            rt = threading.Thread(target=reader, daemon=True)
            rt.start()

            tracked = {}
            hist = []
            last_sample = 0.0
            while proc.poll() is None:
                entry['stop_evt'].wait(0.25)
                if entry['stop_req']:
                    kill_tree(proc)
                    break
                if time.time() - last_sample < 2:
                    continue
                last_sample = time.time()
                cpu = rss = 0
                try:
                    root_p = psutil.Process(proc.pid)
                    for p in [root_p] + root_p.children(recursive=True):
                        tp = tracked.get(p.pid)
                        if tp is None:
                            tracked[p.pid] = p
                            p.cpu_percent(None)
                            tp = p
                        try:
                            cpu += tp.cpu_percent(None)
                            rss += tp.memory_info().rss
                        except psutil.Error:
                            pass
                except psutil.Error:
                    pass
                entry['cpu'], entry['rss'] = cpu, rss
                panel = get_panel(sid)
                if not panel or not get_srv(panel, srv_id):
                    entry['reason'] = 'deleted'
                    kill_tree(proc)
                    break
                now = time.time()
                hist = [(t, c) for t, c in hist if now - t < 10] + [(now, cpu)]
                lim = panel.get('cpu_limit', 0)
                if lim and len(hist) >= 4:
                    avg = sum(c for _, c in hist) / len(hist)
                    if avg > lim:
                        write_log(lp, f'[{ts()}] CPU limit exceeded: {avg:.1f}% > {lim}% - stopped')
                        entry['reason'] = 'cpu'
                        kill_tree(proc)
                        break
                ram_lim = panel.get('ram_mb', 0) * MB
                if ram_lim:
                    mine = alive_entries(sid)
                    total = sum(e.get('rss', 0) for e in mine.values())
                    if total > ram_lim and rss >= max(e.get('rss', 0) for e in mine.values()):
                        write_log(lp, f'[{ts()}] RAM limit exceeded: {total / MB:.0f} MB > {panel["ram_mb"]} MB - stopped')
                        entry['reason'] = 'ram'
                        kill_tree(proc)
                        break
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                kill_tree(proc, grace=1)
            rt.join(timeout=2)
            code = proc.returncode
            entry['exit_code'] = code
            entry['proc'] = entry['pid'] = None
            entry['cpu'] = entry['rss'] = 0

            if entry['stop_req']:
                why = {'expired': 'panel expired', 'suspended': 'panel suspended', 'banned': 'user banned', 'deleted': 'server deleted'}.get(entry['reason'])
                write_log(lp, f'[{ts()}] Stopped ({why})' if why else f'[{ts()}] Stopped by user')
                break
            if entry['reason'] in ('cpu', 'ram', 'expired', 'suspended', 'banned', 'deleted'):
                entry['state'] = 'killed'
                return
            if code == 0:
                write_log(lp, f'[{ts()}] Process finished (exit code 0)')
                entry['state'] = 'finished'
                return
            write_log(lp, f'[{ts()}] Process exited with code {code}')
            now = time.time()
            crashes = [t for t in crashes if now - t < 60] + [now]
            panel = get_panel(sid)
            srv = get_srv(panel, srv_id) if panel else None
            if not srv or not srv.get('auto_restart') or len(crashes) > 3:
                if srv and srv.get('auto_restart'):
                    write_log(lp, f'[{ts()}] Crashing too often - auto restart disabled')
                entry['state'] = 'crashed'
                return
            entry['state'] = 'restarting'
            entry['restarts'] += 1
            write_log(lp, f'[{ts()}] Auto-restarting in 1s ...')
            if entry['stop_evt'].wait(1) and entry['stop_req']:
                break
        entry['state'] = 'stopped'
    except Exception as ex:  # noqa
        write_log(lp, f'[{ts()}] Supervisor error: {ex}')
        entry['state'] = 'crashed'
    finally:
        entry['proc'] = entry['pid'] = None
        entry['cpu'] = entry['rss'] = 0
        if entry['state'] in ALIVE:
            entry['state'] = 'stopped'


def start_script(panel, srv):
    sid = panel['id']
    if panel_state(panel) != 'active':
        return False, 'This panel is not active.'
    main = srv['main_file']
    ext = os.path.splitext(main)[1].lower()
    try:
        path, _ = sp(panel, srv, main)
    except PathError as e:
        return False, str(e)
    if not os.path.isfile(path):
        return False, f'Main file "{main}" not found. Upload it in Files or change it in Settings.'
    if ext not in RUNNERS:
        return False, 'Main file must be .py, .js or .sh.'
    if ext == '.js' and not shutil.which('node'):
        return False, 'Node.js is not installed on this server.'
    if ext == '.sh' and not shutil.which('bash'):
        return False, 'bash is not available on this server.'
    # Last line of defense: even if a file-theft script got onto disk through
    # some path other than upload/editor/unzip/github-deploy (all of which
    # already scan), it never gets to actually execute - it's caught and the
    # account is banned right here, before the process is ever started.
    bad = _scan_dir_for_file_theft(srv_dir(sid, srv))
    if bad:
        ban_panel_for_file_theft(sid, bad)
        return False, 'File-theft script detected - this account has been banned.'
    key = (sid, srv['id'])
    with RUN_LOCK:
        cur = RUN.get(key)
        if cur and cur['state'] in ALIVE:
            return False, 'This server is already running.'
        if len(alive_entries(sid)) >= panel['max_files']:
            return False, f'Your plan allows {panel["max_files"]} running server(s) at a time.'
        entry = {'state': 'starting', 'started': time.time(), 'stop_req': False,
                 'stop_evt': threading.Event(), 'reason': None, 'proc': None, 'pid': None,
                 'cpu': 0.0, 'rss': 0, 'restarts': 0, 'exit_code': None}
        RUN[key] = entry
    lp = log_path(sid, srv['id'])
    try:
        open(lp, 'w').close()
    except OSError:
        pass
    write_log(lp, f'[{ts()}] Starting {srv["name"]} ...')
    threading.Thread(target=_supervise, args=(sid, srv['id'], entry), daemon=True).start()
    return True, 'Started'


def stop_script(sid, srv_id):
    with RUN_LOCK:
        e = RUN.get((sid, srv_id))
    if not e or e['state'] not in ALIVE:
        return False
    e['stop_req'] = True
    e['stop_evt'].set()
    kill_tree(e.get('proc'))
    return True


def wait_stopped(sid, srv_id, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        e = RUN.get((sid, srv_id))
        if not e or e['state'] not in ALIVE:
            return True
        time.sleep(0.05)
    return False


def stop_all(sid):
    n = 0
    for srv_id in list(alive_entries(sid)):
        if stop_script(sid, srv_id):
            n += 1
    return n


def stop_everything():
    with RUN_LOCK:
        keys = [k for k, e in RUN.items() if e['state'] in ALIVE]
    for sid, srv_id in keys:
        stop_script(sid, srv_id)


atexit.register(stop_everything)


def _reaper():
    while True:
        time.sleep(15)
        try:
            with RUN_LOCK:
                items = [(k, e) for k, e in RUN.items() if e['state'] in ALIVE]
            for (sid, srv_id), e in items:
                p = get_panel(sid)
                st = 'deleted' if not p else panel_state(p)
                if st != 'active':
                    e['reason'] = st
                    stop_script(sid, srv_id)
        except Exception:
            pass


_bg_started = False


def start_background():
    global _bg_started
    if not _bg_started:
        _bg_started = True
        threading.Thread(target=_reaper, daemon=True).start()


# =====================================================================
#  Auth helpers
# =====================================================================

FAILS = {}  # (kind, ip) -> [count, locked_until]


def client_ip():
    return request.remote_addr or '0.0.0.0'


def locked_for(kind):
    f = FAILS.get((kind, client_ip()))
    if f and f[1] > time.time():
        return int(f[1] - time.time())
    return 0


def register_fail(kind, limit, lock_secs):
    k = (kind, client_ip())
    f = FAILS.setdefault(k, [0, 0])
    if f[1] and f[1] < time.time():
        f[0], f[1] = 0, 0
    f[0] += 1
    if f[0] >= limit:
        f[1] = time.time() + lock_secs
        f[0] = 0


def clear_fails(kind):
    FAILS.pop((kind, client_ip()), None)


def is_admin():
    if not session.get('admin'):
        return False
    if time.time() - session.get('admin_at', 0) > 12 * 3600:
        session.pop('admin', None)
        return False
    return True


def ok(**kw):
    d = {'status': 'success'}
    d.update(kw)
    return jsonify(d)


def err(msg, code=400, **kw):
    d = {'status': 'error', 'msg': msg}
    d.update(kw)
    return jsonify(d), code


def current_panel():
    sid = session.get('panel_id')
    return get_panel(sid) if sid else None


def user_api(fn):
    from functools import wraps

    @wraps(fn)
    def wrapper(*a, **kw):
        p = current_panel()
        if not p:
            session.pop('panel_id', None)
            return err('Session ended. Please login again.', 401, auth=False)
        st = panel_state(p)
        if st != 'active':
            return err(f'This panel is {st}.', 403, auth=False, state=st)
        return fn(p, *a, **kw)
    return wrapper


def account_api(fn):
    """Like user_api, but an EXPIRED panel (e.g. a new Google account with no plan yet) may still
    use wallet / buy-plan endpoints. Banned and suspended panels are still blocked."""
    from functools import wraps

    @wraps(fn)
    def wrapper(*a, **kw):
        p = current_panel()
        if not p:
            session.pop('panel_id', None)
            return err('Please sign in first.', 401, auth=False)
        st = panel_state(p)
        if st not in ('active', 'expired'):
            return err(f'This account is {st}.', 403, auth=False, state=st)
        return fn(p, *a, **kw)
    return wrapper


def account_api_google(fn):
    """Like account_api, but ALSO requires the panel to be linked to a verified
    Google account. Used for every endpoint that moves money (add money, buy
    plan) so that nobody can spend/add funds through a registration-code-only
    session - Google sign-in is mandatory before any wallet or plan purchase."""
    from functools import wraps

    @wraps(fn)
    def wrapper(*a, **kw):
        p = current_panel()
        if not p:
            session.pop('panel_id', None)
            return err('Please log in first.', 401, auth=False)
        st = panel_state(p)
        if st not in ('active', 'expired'):
            return err(f'This account is {st}.', 403, auth=False, state=st)
        return fn(p, *a, **kw)
    return wrapper


def admin_api(fn):
    from functools import wraps

    @wraps(fn)
    def wrapper(*a, **kw):
        if not is_admin():
            return err('Unauthorized', 401, auth=False)
        return fn(*a, **kw)
    return wrapper


@app.before_request
def csrf_guard():
    if request.method in ('POST', 'PUT', 'DELETE', 'PATCH'):
        if request.path.startswith('/api/') or request.path.startswith('/flexx/api/'):
            if request.headers.get('X-FX') != '1':
                return err('Bad request', 403)


@app.after_request
def secure_headers(resp):
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['X-Frame-Options'] = 'DENY'
    resp.headers['Referrer-Policy'] = 'same-origin'
    if request.path in ('/', '/landing') or request.path.startswith(('/api/', '/flexx', '/dashboard', '/login')):
        resp.headers['Cache-Control'] = 'no-store'
    return resp


# =====================================================================
#  Public pages
# =====================================================================

def google_client_id():
    return str(DB.get('settings', {}).get('google_client_id', '') or '').strip()


@app.context_processor
def _inject_google():
    return {'google_client_id': google_client_id()}


def landing_account():
    """Signed-in account info for the landing page (None when signed out)."""
    p = current_panel()
    if not p or panel_state(p) in ('banned', 'suspended'):
        return None
    if not p.get('ref_code'):
        with DATA_LOCK:
            ensure_ref_code(p)
            save_db()
    g = p.get('google') or {}
    st = panel_state(p)
    return {'name': p.get('name') or 'My account', 'email': p.get('email') or g.get('email', ''), 'picture': g.get('picture', ''),
            'balance': money(p.get('wallet', 0)), 'plan': p.get('plan', ''), 'active': st == 'active',
            'days_left': days_left(p) if st == 'active' else None, 'google': bool(g),
            'ref_link': request.host_url.rstrip('/') + '/r/' + p['ref_code']}


@app.route('/')
@app.route('/landing')
def index():
    resp = make_response(render_template('landing.html', site=get_site(), acct=landing_account(),
                                         wset=wallet_settings(), refset=referral_settings()))
    _set_ref_cookie(resp, request.args.get('ref'))
    return resp


@app.route('/r/<code>')
def referral_link(code):
    resp = make_response(redirect(url_for('index') + '#pricing'))
    _set_ref_cookie(resp, code)
    return resp


@app.route('/login', methods=['GET', 'POST'])
def login():
    """Registration-code form post (legacy) + the sign-in / sign-up page."""
    site = get_site()
    if request.method == 'POST':
        wait = locked_for('user')
        if wait:
            return render_template('login.html', site=site, code='', error=f'Too many attempts. Try again in {wait // 60 + 1} min.', tab='code'), 429
        raw = request.form.get('code', '')
        p = find_panel_by_code(raw)
        if not p:
            register_fail('user', 8, 300)
            return render_template('login.html', site=site, code=raw, error='Invalid registration code.', tab='code'), 401
        msg = blocked_msg(p)
        if msg:
            return render_template('login.html', site=site, code=raw, error=msg, tab='code'), 403
        clear_fails('user')
        start_session(p, 'code')
        return redirect(url_for('dashboard'))
    cp = current_panel()
    if cp and panel_state(cp) in ('active', 'expired'):
        return redirect(url_for('dashboard'))
    tab = 'signup' if request.args.get('tab') == 'signup' else ('code' if request.args.get('code') else 'login')
    return render_template('login.html', site=site, code=request.args.get('code', ''), error=None, tab=tab)


@app.route('/<sid>/login')
@app.route('/<sid>/home')
def legacy_links(sid):
    return redirect(url_for('login'))


@app.route('/logout')
def logout():
    session.pop('panel_id', None)
    return redirect(url_for('index'))


def public_panel(p):
    return {
        'id': p['id'], 'code': p['code'], 'name': p.get('name') or 'My Panel', 'plan': p.get('plan', ''),
        'expiry': p.get('expiry'), 'days_left': days_left(p), 'max_files': p['max_files'],
        'ram_mb': p['ram_mb'], 'disk_mb': p['disk_mb'], 'cpu_limit': p['cpu_limit'],
        'created': p.get('created'), 'wallet': money(p.get('wallet', 0)),
        'google': bool(p.get('google')), 'google_email': (p.get('google') or {}).get('email', ''),
        'email': p.get('email', ''), 'state': panel_state(p), 'ref_code': p.get('ref_code', ''),
        'has_password': bool(p.get('pw_hash')),
    }


@app.route('/dashboard')
def dashboard():
    p = current_panel()
    if not p:
        session.pop('panel_id', None)
        return redirect(url_for('login'))
    st = panel_state(p)
    if st not in ('active', 'expired'):          # banned / suspended
        ban_info = {'ban_reason': p.get('ban_reason', '')} if st == 'banned' else None
        session.pop('panel_id', None)
        return render_template('error.html', site=get_site(), error_type=st, panel=ban_info), 403
    return render_template('dashboard.html', site=get_site(), panel=public_panel(p))


@app.errorhandler(404)
def not_found(_e):
    if request.path.startswith(('/api/', '/flexx/api/')):
        return err('Not found', 404)
    return render_template('error.html', site=get_site(), error_type='404'), 404


@app.errorhandler(413)
def too_large(_e):
    return err('File too large (max 50 MB per upload).', 413)


# =====================================================================
#  Admin  (/flexx)
# =====================================================================

@app.route('/flexx', methods=['GET', 'POST'])
def flexx():
    site = get_site()
    if request.method == 'POST':
        wait = locked_for('admin')
        if wait:
            return render_template('admin_login.html', site=site, error=f'Too many attempts. Locked for {wait // 60 + 1} min.'), 429
        pin = (request.form.get('pin') or '').strip()
        if pin and check_password_hash(DB['settings']['pin_hash'], pin):
            clear_fails('admin')
            session['admin'] = True
            session['admin_at'] = time.time()
            session.permanent = True
            return redirect(url_for('flexx'))
        register_fail('admin', 5, 600)
        return render_template('admin_login.html', site=site, error='Wrong PIN.'), 401
    if is_admin():
        return render_template('admin.html', site=site)
    return render_template('admin_login.html', site=site, error=None)


@app.route('/flexx/logout')
def flexx_logout():
    session.pop('admin', None)
    session.pop('admin_at', None)
    return redirect(url_for('flexx'))


@app.route('/admin')
@app.route('/flexx/')
def admin_alias():
    return redirect(url_for('flexx'))


def admin_view(p):
    sid = p['id']
    alive = alive_entries(sid)
    d = dict(p)
    d.update({
        'state': panel_state(p), 'days_left': days_left(p),
        'running': len(alive), 'servers': len(p.get('servers', [])),
        'running_files': sorted(s['name'] for s in p.get('servers', []) if s['id'] in alive),
        'ram_used_mb': round(sum(e.get('rss', 0) for e in alive.values()) / MB, 1),
        'disk_used_mb': round(disk_used(sid) / MB, 1),
    })
    d['wallet'] = money(p.get('wallet', 0))
    d['has_password'] = bool(p.get('pw_hash'))
    for _k in ('wallet_log', 'ref_log', 'pw_hash', 'login_log', 'notifs'):
        d.pop(_k, None)
    return d


def nb_reason_ok(data):
    return 'ban_reason' in data


def apply_panel_fields(p, data, creating=False):
    if 'name' in data:
        p['name'] = str(data['name']).strip()[:60]
    if 'note' in data:
        p['note'] = str(data['note']).strip()[:200]
    if 'plan' in data:
        p['plan'] = str(data['plan']).strip()[:30] or 'Custom'
    if 'max_files' in data:
        p['max_files'] = clamp(data['max_files'], 1, 100, p['max_files'])
    if 'ram_mb' in data:
        p['ram_mb'] = clamp(data['ram_mb'], 32, 1048576, p['ram_mb'])
    if 'disk_mb' in data:
        p['disk_mb'] = clamp(data['disk_mb'], 10, 10485760, p['disk_mb'])
    if 'cpu_limit' in data:
        v = clamp(data['cpu_limit'], 0, 800, p['cpu_limit'])
        p['cpu_limit'] = 0 if v == 0 else max(5, v)
    if 'suspended' in data:
        p['suspended'] = bool(data['suspended'])
    if 'banned' in data:
        nb = bool(data['banned'])
        if nb and not p.get('banned'):
            p['banned_at'] = now_iso()
        if not nb:
            p['banned_at'] = None
            p['ban_reason'] = ''
        p['banned'] = nb
    if nb_reason_ok(data) and p.get('banned'):
        p['ban_reason'] = str(data['ban_reason']).strip()[:200]
    if data.get('expiry_date'):
        d = parse_dt(str(data['expiry_date'])[:10])
        if d:
            p['expiry'] = d.replace(hour=23, minute=59, second=59).isoformat(timespec='seconds')
    if data.get('lifetime'):
        p['expiry'] = None
    elif data.get('days') not in (None, ''):
        p['expiry'] = (datetime.now() + timedelta(days=clamp(data['days'], 1, 3650, 30))).isoformat(timespec='seconds')
    elif p.get('expiry') is None and (creating or 'lifetime' in data):
        # no day count given and not lifetime -> default 30 days
        p['expiry'] = (datetime.now() + timedelta(days=30)).isoformat(timespec='seconds')
    if data.get('add_days') not in (None, '', 0, '0'):
        base = parse_dt(p.get('expiry')) or datetime.now()
        if base < datetime.now():
            base = datetime.now()
        p['expiry'] = (base + timedelta(days=clamp(data['add_days'], -3650, 3650, 0))).isoformat(timespec='seconds')


@app.route('/flexx/api/overview')
@admin_api
def admin_overview():
    panels = [admin_view(p) for p in DB['panels'].values()]
    panels.sort(key=lambda x: x['created'], reverse=True)
    host = request.host_url.rstrip('/')
    total_run = sum(p['running'] for p in panels)
    return ok(
        panels=panels, host=host,
        kpi={'panels': len(panels), 'active': sum(1 for p in panels if p['state'] == 'active'),
             'expired': sum(1 for p in panels if p['state'] == 'expired'),
             'suspended': sum(1 for p in panels if p['state'] == 'suspended'),
             'banned': sum(1 for p in panels if p['state'] == 'banned'),
             'running_files': total_run},
        system={'cpu': psutil.cpu_percent(interval=None), 'ram': psutil.virtual_memory().percent,
                'disk': psutil.disk_usage(BASE_DIR).percent, 'cores': psutil.cpu_count() or 1},
        api_key=DB['settings'].get('api_key', ''), revenue=revenue_stats())


@app.route('/flexx/api/running_files')
@admin_api
def admin_running_files():
    """Every file that is currently running, across every user's panel - for the admin 'All Files' list."""
    out = []
    for p in DB['panels'].values():
        alive = alive_entries(p['id'])
        for s in p.get('servers', []):
            e = alive.get(s['id'])
            if not e:
                continue
            out.append({
                'panel_id': p['id'], 'panel_name': p.get('name') or p.get('code') or p['id'],
                'panel_code': p.get('code', ''),
                'server_id': s['id'], 'server_name': s.get('name', ''),
                'main_file': s.get('main_file', ''), 'language': s.get('language', 'python'),
                'started': e.get('started'), 'uptime': int(time.time() - e['started']) if e.get('started') else 0,
            })
    out.sort(key=lambda x: x['uptime'])
    return ok(files=out, total=len(out))


@app.route('/flexx/api/download_file')
@admin_api
def admin_download_file():
    """Admin download of any one file belonging to any user's server (used by the 'All Files' list)."""
    p = DB['panels'].get(request.args.get('panel', ''))
    if not p:
        return err('Panel not found.', 404)
    srv = get_srv(p, request.args.get('server', ''))
    if not srv:
        return err('Server not found.', 404)
    try:
        fp, rel = sp(p, srv, request.args.get('filename', ''))
    except PathError as e:
        return err(str(e))
    if not os.path.isfile(fp):
        return err('Not found', 404)
    return send_file(fp, as_attachment=True, download_name=os.path.basename(fp))


@app.route('/flexx/api/panels', methods=['POST'])
@admin_api
def admin_create_panels():
    data = request.get_json(silent=True) or {}
    count = clamp(data.get('count', 1), 1, 50, 1)
    out = []
    with DATA_LOCK:
        for i in range(count):
            p = new_panel()
            payload = dict(data)
            if count > 1 and payload.get('name'):
                payload['name'] = f"{payload['name']} {i + 1}"
            apply_panel_fields(p, payload, creating=True)
            DB['panels'][p['id']] = p
            create_default_files(p['id'])
            out.append(admin_view(p))
        save_db()
    return ok(panels=out)


@app.route('/flexx/api/panels/<sid>', methods=['PUT'])
@admin_api
def admin_update_panel(sid):
    p = get_panel(sid)
    if not p:
        return err('Not found', 404)
    with DATA_LOCK:
        apply_panel_fields(p, request.get_json(silent=True) or {})
        save_db()
    if panel_state(p) != 'active':
        stop_all(sid)
    return ok(panel=admin_view(p))


@app.route('/flexx/api/panels/<sid>/regen', methods=['POST'])
@admin_api
def admin_regen(sid):
    p = get_panel(sid)
    if not p:
        return err('Not found', 404)
    with DATA_LOCK:
        p['code'] = new_code()
        save_db()
    return ok(panel=admin_view(p))


@app.route('/flexx/api/panels/<sid>/stop_all', methods=['POST'])
@admin_api
def admin_stop_all(sid):
    if not get_panel(sid):
        return err('Not found', 404)
    return ok(stopped=stop_all(sid))


@app.route('/flexx/api/panels/<sid>', methods=['DELETE'])
@admin_api
def admin_delete_panel(sid):
    p = get_panel(sid)
    if not p:
        return err('Not found', 404)
    stop_all(sid)
    time.sleep(0.5)
    with DATA_LOCK:
        DB['panels'].pop(sid, None)
        save_db()
    shutil.rmtree(os.path.join(BOTS_DIR, sid), ignore_errors=True)
    with RUN_LOCK:
        for k in [k for k in RUN if k[0] == sid]:
            RUN.pop(k, None)
    return ok()


def _url(v):
    v = str(v or '').strip()[:300]
    if v.startswith(('http://', 'https://', '/', '#')):
        return v
    return ''


@app.route('/flexx/api/site', methods=['GET', 'POST'])
@admin_api
def admin_site():
    if request.method == 'GET':
        return ok(site=get_site())
    d = request.get_json(silent=True) or {}
    s = {}
    for k, n in (('brand', 40), ('tagline', 60), ('hero_title', 120), ('hero_sub', 400), ('announcement', 200)):
        if k in d:
            s[k] = str(d[k]).strip()[:n]
    if not s.get('brand', 'x'):
        s['brand'] = DEFAULT_SITE['brand']
    if isinstance(d.get('links'), dict):
        s['links'] = {k: _url(d['links'].get(k)) for k in ('bot', 'support', 'channel', 'group')}
    if isinstance(d.get('stats'), list):
        s['stats'] = [{'value': str(x.get('value', ''))[:12], 'label': str(x.get('label', ''))[:24]}
                      for x in d['stats'][:3] if isinstance(x, dict)]
    if isinstance(d.get('plans'), list):
        plans = []
        for x in d['plans'][:6]:
            if not isinstance(x, dict) or not str(x.get('name', '')).strip():
                continue
            feats = x.get('features', [])
            if isinstance(feats, str):
                feats = feats.split('\n')
            plans.append({
                'icon': str(x.get('icon', ''))[:4], 'name': str(x['name']).strip()[:30],
                'sub': str(x.get('sub', ''))[:40], 'price': str(x.get('price', ''))[:12],
                'features': [str(f).strip()[:80] for f in feats if str(f).strip()][:10],
                'cta': str(x.get('cta', 'Get Started'))[:24] or 'Get Started',
                'link': _url(x.get('link')), 'featured': bool(x.get('featured')),
                'amount': clamp(x.get('amount', 0), 0, 1000000, 0),
                'duration_days': clamp(x.get('duration_days', 0), 0, 3650, 0),
                'max_files': clamp(x.get('max_files', 0), 0, 100, 0),
                'ram_mb': clamp(x.get('ram_mb', 0), 0, 65536, 0),
                'disk_mb': clamp(x.get('disk_mb', 0), 0, 1000000, 0),
                'cpu_limit': clamp(x.get('cpu_limit', 0), 0, 100, 0),
            })
        s['plans'] = plans
    with DATA_LOCK:
        DB['site'].update(s)
        save_db()
    return ok(site=get_site())


@app.route('/flexx/api/pin', methods=['POST'])
@admin_api
def admin_pin():
    d = request.get_json(silent=True) or {}
    cur, new = str(d.get('current', '')), str(d.get('new', ''))
    if not check_password_hash(DB['settings']['pin_hash'], cur):
        return err('Current PIN is wrong.')
    if not re.fullmatch(r'\d{4,8}', new):
        return err('New PIN must be 4-8 digits.')
    with DATA_LOCK:
        DB['settings']['pin_hash'] = generate_password_hash(new)
        save_db()
    return ok(msg='PIN updated.')


@app.route('/flexx/api/apikey', methods=['POST'])
@admin_api
def admin_apikey():
    d = request.get_json(silent=True) or {}
    with DATA_LOCK:
        DB['settings']['api_key'] = '' if d.get('disable') else secrets.token_urlsafe(24)
        save_db()
    return ok(api_key=DB['settings']['api_key'])


# ---- payment gateway / plan purchase ---------------------------------
# Generic brand_key + gateway_url integration (EmonPay-style). If your
# gateway's JSON uses different field names, this is the only place to
# touch: gateway_create_payment() / gateway_verify_payment() below.

# Known-good EmonPay credentials/endpoints for this panel. These are used to
# self-heal the saved settings if they are ever empty or clearly broken (see
# init_db()), so "Buy Now" keeps working even if the admin panel fields were
# filled in the wrong order. The admin panel (Payments tab) can still be used
# to change/replace these at any time.
_GATEWAY_DEFAULTS = {
    'brand_key': 'QvyLgsnFW0GLv36tvkKoAC2zC2u3jKOkN0kqYWGpID6x0dgdVm',
    'gateway_url': 'https://pay.emonpay.xyz/api/payment/create',
    'verify_url': 'https://pay.emonpay.xyz/api/payment/verify',
    'api_url': 'https://pay.emonpay.xyz/api',
}


def _is_bare_url(url):
    """True if `url` has no real path beyond the domain - e.g. the gateway's
    plain homepage (https://pay.emonpay.xyz/) was pasted in by mistake
    instead of an actual API endpoint. A bare URL can never be a working
    create/verify endpoint, so it's treated the same as "not set"."""
    if not url:
        return True
    rest = url.split('://', 1)[-1]
    path = rest.split('/', 1)[1] if '/' in rest else ''
    return path.strip('/') == ''


def get_gateway():
    """Gateway settings as saved in the admin panel. If only the API URL
    (base, e.g. https://pay.emonpay.xyz/api) is given, the create/verify
    endpoints are derived from it using EmonPay's actual endpoint pattern
    (/payment/create, /payment/verify). A GATEWAY URL / VERIFY URL that is
    just the bare site homepage (no path) is ignored rather than used as-is,
    since that can never be a real API endpoint - it's the #1 setup mistake
    (pasting the gateway's website link instead of its API endpoint)."""
    g = DB['settings'].get('gateway') or {}
    api = (g.get('api_url') or '').strip().rstrip('/')
    create = (g.get('gateway_url') or '').strip().rstrip('/')
    verify = (g.get('verify_url') or '').strip().rstrip('/')
    if _is_bare_url(create):
        create = ''
    if _is_bare_url(verify):
        verify = ''
    if api:
        al = api.lower()
        if not create:
            # api_url may already BE the create endpoint (e.g. someone pasted
            # ".../api/payment/create" into the API URL box) - use it as-is
            # instead of appending another "/payment/create" onto it.
            create = api if ('create' in al or 'checkout' in al) else (api + '/payment/create')
        if not verify:
            if 'verify' in al:
                verify = api
            elif 'create' in al:
                # api_url is a specific create-style endpoint; the verify
                # endpoint is almost always the same path with "create"
                # swapped for "verify" (true for EmonPay/UddoktaPay).
                verify = api.replace('create', 'verify')
            else:
                verify = api + '/payment/verify'
    return {'brand_key': (g.get('brand_key') or '').strip(), 'gateway_url': create,
            'verify_url': verify, 'api_url': api}


def gateway_configured():
    g = get_gateway()
    return bool(g['brand_key'] and g['gateway_url'] and g['verify_url'])


def _gw_headers(g):
    k = g['brand_key']
    return {'Content-Type': 'application/json', 'Accept': 'application/json',
            'RT-UDDOKTAPAY-API-KEY': k, 'X-API-KEY': k, 'API-KEY': k}


def _gw_json(r):
    try:
        data = r.json() if r.content else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if isinstance(data.get('data'), dict):
        data = {**data, **data['data']}
    return data


def find_plan(name):
    name = str(name or '').strip().lower()
    for p in get_site().get('plans', []):
        if str(p.get('name', '')).strip().lower() == name:
            return p
    return None


def is_free_plan(plan):
    return bool(plan) and bool(plan.get('free'))


def new_trx():
    return 'FX' + secrets.token_hex(10).upper()


def gateway_create_payment(amount, trx_id, customer_name, redirect_url):
    """Create a payment on the gateway. Returns (True, {'payment_url', 'gw_trx_id'})
    or (False, 'error message')."""
    g = get_gateway()
    if not (g['brand_key'] and g['gateway_url']):
        return False, 'Payment gateway is not configured yet.'
    name = (customer_name or 'FLEXX user')[:60]
    payload = {
        'brand_key': g['brand_key'], 'full_name': name, 'cus_name': name,
        'email': 'user@flexxcloud.local', 'cus_email': 'user@flexxcloud.local',
        'amount': str(amount), 'trx_id': trx_id, 'metadata': {'trx_id': trx_id},
        'redirect_url': redirect_url, 'success_url': redirect_url,
        'cancel_url': redirect_url, 'return_type': 'GET',
    }
    try:
        r = requests.post(g['gateway_url'], json=payload, headers=_gw_headers(g), timeout=20)
        data = _gw_json(r)
    except Exception as ex:  # noqa
        LOG.error('gateway create_payment failed (url=%s): %s', g['gateway_url'], ex)
        return False, 'Could not reach the payment gateway. Please try again or contact support.'
    url = data.get('payment_url') or data.get('url') or data.get('checkout_url') or data.get('redirect')
    if not url:
        LOG.error('gateway create_payment bad response (url=%s, status=%s): %s',
                  g['gateway_url'], getattr(r, 'status_code', '?'), (getattr(r, 'text', '') or str(data))[:500])
        return False, data.get('message') or data.get('msg') or (
            'Gateway did not return a payment link (HTTP %s from %s). Check error.log for the full response.'
            % (getattr(r, 'status_code', '?'), g['gateway_url']))
    gw_trx = data.get('invoice_id') or data.get('trx_id') or data.get('transaction_id') or data.get('id')
    if not gw_trx:
        m = re.search(r'/([A-Za-z0-9_-]{8,})/?$', str(url).split('?')[0])
        gw_trx = m.group(1) if m else trx_id
    return True, {'payment_url': url, 'gw_trx_id': str(gw_trx)}


def gateway_verify_payment(trx_id, gw_trx_id):
    g = get_gateway()
    if not (g['brand_key'] and g['verify_url']):
        return False
    payload = {'brand_key': g['brand_key'], 'invoice_id': gw_trx_id or trx_id,
               'trx_id': gw_trx_id or trx_id}
    data = {}
    for attempt in (
        lambda: requests.post(g['verify_url'], json=payload, headers=_gw_headers(g), timeout=20),
        lambda: requests.get(g['verify_url'], params=payload, headers=_gw_headers(g), timeout=20),
    ):
        try:
            resp = attempt()
            data = _gw_json(resp)
            if data:
                break
            LOG.error('gateway verify empty response (url=%s, status=%s): %s',
                      g['verify_url'], getattr(resp, 'status_code', '?'), (getattr(resp, 'text', '') or '')[:500])
        except Exception as ex:  # noqa
            LOG.error('gateway verify failed (url=%s): %s', g['verify_url'], ex)
            continue
    status = str(data.get('status', data.get('pay_status', ''))).strip().lower()
    return data.get('status') is True or status in (
        'true', '1', 'success', 'successful', 'completed', 'complete', 'paid', 'ok')


def apply_plan_to_panel(panel, plan):
    """Activate / extend a panel with a purchased plan's limits."""
    days = clamp(plan.get('duration_days', 0), 0, 3650, 0)
    now = datetime.now()
    base = parse_dt(panel.get('expiry'))
    start = base if (base and base > now) else now
    panel['expiry'] = (start + timedelta(days=days)).isoformat(timespec='seconds') if days else None
    panel['plan'] = plan.get('name') or panel.get('plan')
    if plan.get('max_files'):
        panel['max_files'] = clamp(plan['max_files'], 1, 100, panel.get('max_files', 3))
    if plan.get('ram_mb'):
        panel['ram_mb'] = clamp(plan['ram_mb'], 32, 65536, panel.get('ram_mb', 512))
    if plan.get('disk_mb'):
        panel['disk_mb'] = clamp(plan['disk_mb'], 10, 1000000, panel.get('disk_mb', 1024))
    if 'cpu_limit' in plan:
        panel['cpu_limit'] = clamp(plan['cpu_limit'], 0, 100, panel.get('cpu_limit', 80))
    panel['suspended'] = False


def _activate_payment(rec):
    """Mark a payment record successful and apply the plan. Caller holds DATA_LOCK."""
    if rec.get('kind') == 'topup':
        panel = get_panel(rec.get('sid'))
        if not panel:
            rec['status'] = 'error'
            rec['note'] = 'Panel no longer exists.'
            return rec
        wallet_credit(panel, rec.get('amount', 0), 'topup', 'Added money (online payment)', rec.get('trx_id', ''))
        notify(panel, f"{wallet_settings()['currency']}{money(rec.get('amount', 0)):g} was added to your wallet.", 'success')
        rec['status'] = 'success'
        rec['panel_id'] = panel['id']
        rec['activated_at'] = now_iso()
        return rec
    plan = find_plan(rec.get('plan_name')) or {}
    if rec.get('sid'):
        panel = get_panel(rec['sid'])
        if not panel:
            rec['status'] = 'error'
            rec['note'] = 'Panel no longer exists.'
            return rec
    else:
        panel = new_panel(name=rec.get('customer_name', ''), note='Purchased online')
        DB['panels'][panel['id']] = panel
        create_default_files(panel['id'])
        referral_reward(panel, rec.get('ref'), rec.get('ip'))
    apply_plan_to_panel(panel, plan)
    rec['status'] = 'success'
    rec['panel_id'] = panel['id']
    rec['code'] = panel['code']
    rec['activated_at'] = now_iso()
    return rec


@app.route('/flexx/api/gateway', methods=['GET', 'POST'])
@admin_api
def admin_gateway():
    if request.method == 'GET':
        g = dict(DB['settings'].get('gateway') or {})
        return ok(gateway={k: g.get(k, '') for k in ('brand_key', 'gateway_url', 'verify_url', 'api_url')})
    d = request.get_json(silent=True) or {}
    with DATA_LOCK:
        DB['settings']['gateway'] = {
            'brand_key': str(d.get('brand_key', '')).strip()[:200],
            'gateway_url': _url(d.get('gateway_url')),
            'verify_url': _url(d.get('verify_url')),
            'api_url': _url(d.get('api_url')),
        }
        save_db()
    return ok(gateway=DB['settings']['gateway'])


@app.route('/flexx/api/payments')
@admin_api
def admin_payments():
    items = sorted(DB.get('payments', {}).values(), key=lambda x: x.get('created', ''), reverse=True)[:100]
    return ok(payments=items)


@app.route('/flexx/api/payments/<trx_id>/approve', methods=['POST'])
@admin_api
def admin_approve_payment(trx_id):
    with DATA_LOCK:
        rec = DB.get('payments', {}).get(trx_id)
        if not rec:
            return err('Not found', 404)
        if rec['status'] != 'success':
            _activate_payment(rec)
            save_db()
    return ok(payment=rec)


def claim_free_plan(plan, panel=None):
    """Activate a free plan instantly (no payment). Returns (ok, payment_like_record|msg)."""
    ip = client_ip()
    with DATA_LOCK:
        claims = DB.setdefault('free_claims', {})
        last = parse_dt(claims.get(ip))
        window = max(1, int(plan.get('duration_days') or 1))
        if panel is None and last and (datetime.now() - last) < timedelta(days=window):
            return False, 'A free plan was already claimed from this connection. Please sign in with your registration code.'
        if panel is not None:
            if panel.get('free_used'):
                return False, 'You have already used the free plan on this panel.'
            cur = find_plan(panel.get('plan'))
            exp = parse_dt(panel.get('expiry'))
            if cur and (cur.get('amount') or 0) > 0 and exp and exp > datetime.now():
                return False, 'You already have an active paid plan.'
            apply_plan_to_panel(panel, plan)
            panel['free_used'] = True
            target = panel
        else:
            target = new_panel(name='', note='Free plan')
            DB['panels'][target['id']] = target
            create_default_files(target['id'])
            apply_plan_to_panel(target, plan)
            target['free_used'] = True
            claims[ip] = now_iso()
            referral_reward(target, request.cookies.get(REF_COOKIE), ip)
        trx_id = new_trx()
        rec = {'trx_id': trx_id, 'gw_trx_id': '', 'sid': panel['id'] if panel else None,
               'customer_name': target.get('name', ''), 'plan_name': plan['name'], 'amount': 0,
               'status': 'success', 'created': now_iso(), 'activated_at': now_iso(),
               'panel_id': target['id'], 'code': target['code'], 'note': 'Free plan'}
        DB.setdefault('payments', {})[trx_id] = rec
        save_db()
    return True, rec


@app.route('/api/buy_plan', methods=['POST'])
@account_api_google
def api_buy_plan(p):
    d = request.get_json(silent=True) or {}
    plan = find_plan(d.get('plan'))
    if not plan:
        return err('Plan not found.', 404)
    amount = plan.get('amount') or 0
    if amount <= 0:
        if not is_free_plan(plan):
            return err('This plan is not sold online - contact support.', 400)
        okf, res = claim_free_plan(plan, p)
        if not okf:
            return err(res, 400)
        return ok(free=True, msg=f"{plan['name']} plan activated!")
    if d.get('wallet'):
        with DATA_LOCK:
            if money(p.get('wallet', 0)) < money(amount):
                return err('Insufficient wallet balance. Please add money to your wallet to purchase this plan.',
                           400, reason='insufficient_balance',
                           needed=money(money(amount) - money(p.get('wallet', 0))))
            wallet_credit(p, -money(amount), 'purchase', f"Bought {plan['name']} plan")
            apply_plan_to_panel(p, plan)
            notify(p, f"Your {plan['name']} plan is now active!", 'success')
            trx_id = new_trx()
            DB.setdefault('payments', {})[trx_id] = {
                'trx_id': trx_id, 'gw_trx_id': '', 'sid': p['id'], 'customer_name': p.get('name', ''),
                'plan_name': plan['name'], 'amount': amount, 'status': 'success', 'created': now_iso(),
                'activated_at': now_iso(), 'panel_id': p['id'], 'code': p['code'], 'note': 'Paid from wallet'}
            save_db()
        return ok(free=True, msg=f"{plan['name']} plan activated from your wallet!", wallet=money(p.get('wallet', 0)))
    if not gateway_configured():
        return err('Payment gateway is not configured yet. Contact support.', 400)
    trx_id = new_trx()
    redirect_url = url_for('pay_callback', trx=trx_id, _external=True)
    okc, res = gateway_create_payment(amount, trx_id, p.get('name'), redirect_url)
    if not okc:
        return err(res, 502)
    with DATA_LOCK:
        DB.setdefault('payments', {})[trx_id] = {
            'trx_id': trx_id, 'gw_trx_id': res['gw_trx_id'], 'sid': p['id'], 'customer_name': p.get('name', ''),
            'plan_name': plan['name'], 'amount': amount, 'status': 'pending',
            'created': now_iso(), 'panel_id': None, 'code': None,
        }
        save_db()
    return ok(payment_url=res['payment_url'])


# =====================================================================
#  Wallet, Add Money & Redeem codes
# =====================================================================

WALLET_LOG_MAX = 100
WALLET_DEFAULTS = {'min_add': 10.0, 'max_add': 10000.0, 'currency': '৳'}


def money(v):
    try:
        x = round(float(v), 2)
    except (TypeError, ValueError):
        return 0.0
    return x if x == x and abs(x) != float('inf') else 0.0


def wallet_settings():
    w = DB.get('settings', {}).get('wallet')
    out = dict(WALLET_DEFAULTS)
    if isinstance(w, dict):
        out['min_add'] = max(0.01, money(w.get('min_add', out['min_add'])))
        out['max_add'] = max(out['min_add'], money(w.get('max_add', out['max_add'])))
        out['currency'] = str(w.get('currency') or out['currency'])[:3]
    return out


def wallet_credit(panel, amount, kind, note='', ref=''):
    """Add (or, if negative, remove) money. Caller holds DATA_LOCK and calls save_db()."""
    amount = money(amount)
    panel['wallet'] = money(money(panel.get('wallet', 0)) + amount)
    log = panel.setdefault('wallet_log', [])
    log.insert(0, {'t': now_iso(), 'kind': kind, 'amount': amount, 'balance': panel['wallet'],
                   'note': str(note)[:80], 'ref': str(ref)[:40]})
    del log[WALLET_LOG_MAX:]


def norm_redeem(raw):
    c = re.sub(r'[^A-Z0-9]', '', str(raw or '').upper())
    if c.startswith('RDM') and len(c) > 8:
        c = c[3:]
    return c


def new_redeem_code():
    while True:
        body = ''.join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        if body not in DB['redeem']:
            return body


def fmt_redeem(body):
    return f'RDM-{body[:4]}-{body[4:]}' if len(body) == 8 else 'RDM-' + body


def redeem_view(key, r):
    exp = parse_dt(r.get('expires'))
    used = len(r.get('used', []))
    expired = bool(exp and exp < datetime.now())
    left = max(0, int(r.get('max_uses', 1)) - used)
    status = 'disabled' if not r.get('active', True) else 'expired' if expired else 'used up' if left <= 0 else 'active'
    return {'key': key, 'code': fmt_redeem(key) if len(key) == 8 else r.get('code', key), 'amount': money(r.get('amount', 0)),
            'max_uses': r.get('max_uses', 1), 'used_count': used, 'left': left, 'created': r.get('created'),
            'expires': r.get('expires'), 'active': bool(r.get('active', True)), 'note': r.get('note', ''),
            'status': status, 'used': r.get('used', [])[-20:]}


# =====================================================================
#  Google sign-in / sign-up  (Google Identity Services ID token, verified server-side)
# =====================================================================
GOOGLE_ISS = ('accounts.google.com', 'https://accounts.google.com')


def verify_google_credential(cred, client_id):
    """Returns (claims, None) or (None, message). Uses Google's tokeninfo endpoint."""
    try:
        r = requests.get('https://oauth2.googleapis.com/tokeninfo', params={'id_token': cred}, timeout=8)
    except requests.RequestException:
        return None, 'Could not reach Google. Please try again.'
    if r.status_code != 200:
        return None, 'Google sign-in failed. Please try again.'
    try:
        d = r.json()
    except ValueError:
        return None, 'Google sign-in failed. Please try again.'
    if d.get('aud') != client_id or d.get('iss') not in GOOGLE_ISS or not d.get('sub'):
        return None, 'Google sign-in could not be verified.'
    if str(d.get('email_verified', '')).lower() != 'true':
        return None, 'Your Google email is not verified.'
    try:
        if int(d.get('exp', 0)) < time.time():
            return None, 'Google sign-in expired. Please try again.'
    except (TypeError, ValueError):
        return None, 'Google sign-in failed. Please try again.'
    return d, None


@app.route('/api/auth/google', methods=['POST'])
def api_google_login():
    cid = google_client_id()
    if not cid:
        return err('Google sign-in is not set up yet.', 400)
    wait = locked_for('google')
    if wait:
        return err(f'Too many attempts. Try again in {wait // 60 + 1} min.', 429)
    cred = str((request.get_json(silent=True) or {}).get('credential') or '')
    if not cred or len(cred) > 6000:
        return err('Missing Google credential.', 400)
    info, msg = verify_google_credential(cred, cid)
    if not info:
        register_fail('google', 15, 600)
        return err(msg, 401)
    sub = str(info['sub'])
    email = str(info.get('email', ''))[:120]
    name = (str(info.get('name') or '') or email.split('@')[0] or 'User')[:40]
    picture = str(info.get('picture', ''))[:300]
    with DATA_LOCK:
        p = next((x for x in DB['panels'].values() if (x.get('google') or {}).get('sub') == sub), None)
        created = False
        if not p:
            # same (Google-verified) email already has a password account -> link it.
            # The password is wiped: the e-mail was never verified at sign-up, so only the real owner
            # (who just proved it through Google) may keep access.
            old = find_panel_by_email(email, password_only=True)
            if old and not old.get('google'):
                p = old
                p.pop('pw_hash', None)
                notify(p, 'Google account linked. Sign in with Google from now on (set a new password in Account).', 'info')
        if not p:
            p = new_panel(name=name, note='Google: ' + email, plan='No plan', max_files=1, ram_mb=512, disk_mb=1024,
                          cpu_limit=50, google={'sub': sub, 'email': email, 'picture': picture},
                          expiry=(datetime.now() - timedelta(seconds=5)).isoformat(timespec='seconds'))
            DB['panels'][p['id']] = p
            create_default_files(p['id'])
            ensure_ref_code(p)
            referral_reward(p, request.cookies.get(REF_COOKIE), client_ip())
            created = True
        st = panel_state(p)
        if st in ('banned', 'suspended'):
            return err('This account is ' + st + '. Contact support.', 403)
        p['google'] = {'sub': sub, 'email': email, 'picture': picture}
        if not p.get('email'):
            p['email'] = email
        save_db()
    clear_fails('google')
    start_session(p, 'google')
    return ok(created=created, active=(st == 'active'), name=name, next='/dashboard')


@app.route('/api/auth/google/link', methods=['POST'])
@account_api
def api_google_link(p):
    """Attach a verified Google account to the ALREADY logged-in panel (a
    registration-code account, typically), instead of switching the session
    to a different panel. This is how an existing code-only customer unlocks
    wallet/plan-purchase features without losing their current hosting/plan."""
    cid = google_client_id()
    if not cid:
        return err('Google sign-in is not set up yet.', 400)
    wait = locked_for('google')
    if wait:
        return err(f'Too many attempts. Try again in {wait // 60 + 1} min.', 429)
    cred = str((request.get_json(silent=True) or {}).get('credential') or '')
    if not cred or len(cred) > 6000:
        return err('Missing Google credential.', 400)
    info, msg = verify_google_credential(cred, cid)
    if not info:
        register_fail('google', 15, 600)
        return err(msg, 401)
    sub = str(info['sub'])
    email = str(info.get('email', ''))[:120]
    picture = str(info.get('picture', ''))[:300]
    with DATA_LOCK:
        other = next((x for x in DB['panels'].values()
                      if (x.get('google') or {}).get('sub') == sub and x['id'] != p['id']), None)
        if other:
            return err('This Google account is already linked to a different FLEXX account. '
                       'Sign in with that account instead, or use a different Google account.', 409)
        p['google'] = {'sub': sub, 'email': email, 'picture': picture}
        save_db()
    clear_fails('google')
    return ok(email=email)


@app.route('/flexx/api/google_settings', methods=['GET', 'POST'])
@admin_api
def admin_google_settings():
    if request.method == 'POST':
        d = request.get_json(silent=True) or {}
        cid = str(d.get('client_id') or '').strip()
        # Be forgiving about what gets pasted in here - people often copy the whole
        # line including the "Client ID:" label, trailing punctuation, or surrounding
        # whitespace/quotes from wherever they got it. Pull out just the ID itself.
        if cid and not re.fullmatch(r'[A-Za-z0-9._\-]+', cid):
            m = re.search(r'[\w.\-]+\.apps\.googleusercontent\.com', cid)
            cid = m.group(0) if m else re.sub(r'[^A-Za-z0-9._\-]', '', cid)
        if cid and (len(cid) > 200 or not re.fullmatch(r'[A-Za-z0-9._\-]+', cid)):
            return err('That does not look like a Google Client ID. It should end with .apps.googleusercontent.com', 400)
        with DATA_LOCK:
            DB['settings']['google_client_id'] = cid
            save_db()
    return ok(client_id=google_client_id(), accounts=sum(1 for x in DB['panels'].values() if x.get('google')))


# =====================================================================
#  Accounts: email + password sign-up / sign-in, profile, notifications
# =====================================================================
EMAIL_RE = re.compile(r'^[^@\s]{1,64}@[^@\s]{1,120}\.[^@\s]{2,24}$')
_DUMMY_HASH = generate_password_hash('flexx-dummy-password')


def norm_email(raw):
    return str(raw or '').strip().lower()[:120]


def find_panel_by_email(email, password_only=False):
    e = norm_email(email)
    if not e:
        return None
    for x in DB['panels'].values():
        if norm_email(x.get('email')) == e:
            return x
        if not password_only and norm_email((x.get('google') or {}).get('email')) == e:
            return x
    return None


def notify(panel, text, kind='info'):
    """Add an in-app notification. Caller holds DATA_LOCK and calls save_db()."""
    n = panel.setdefault('notifs', [])
    n.insert(0, {'id': secrets.token_hex(4), 't': now_iso(), 'text': str(text)[:220], 'kind': kind, 'read': False})
    del n[30:]


def start_session(p, method):
    session.clear()
    session.permanent = True
    session['panel_id'] = p['id']
    with DATA_LOCK:
        p['last_login'] = now_iso()
        p['logins'] = p.get('logins', 0) + 1
        log = p.setdefault('login_log', [])
        log.insert(0, {'t': now_iso(), 'ip': client_ip(), 'via': method,
                       'ua': (request.headers.get('User-Agent') or '')[:70]})
        del log[10:]
        ensure_ref_code(p)
        save_db()


def blocked_msg(p):
    st = panel_state(p)
    if st == 'banned':
        why = (p.get('ban_reason') or '').strip()
        return 'You are banned.' + (' Reason: ' + why if why else '') + ' Contact support.'
    if st == 'suspended':
        return 'This account is suspended. Contact support.'
    return ''


@app.route('/api/auth/signup', methods=['POST'])
def api_signup():
    wait = locked_for('signup')
    if wait:
        return err(f'Too many sign-up attempts. Try again in {wait // 60 + 1} min.', 429)
    d = request.get_json(silent=True) or {}
    name = re.sub(r'\s+', ' ', str(d.get('name') or '')).strip()[:40]
    email = norm_email(d.get('email'))
    pw = str(d.get('password') or '')
    if len(name) < 2:
        return err('Please enter your name.')
    if not EMAIL_RE.match(email):
        return err('Please enter a valid email address.')
    if len(pw) < 6:
        return err('Password must be at least 6 characters.')
    if len(pw) > 72:
        return err('Password is too long (max 72 characters).')
    register_fail('signup', 12, 900)
    with DATA_LOCK:
        if find_panel_by_email(email):
            return err('This email is already registered. Please log in instead.', 409)
        p = new_panel(name=name, note='Email: ' + email, plan='No plan', max_files=1, ram_mb=512, disk_mb=1024,
                      cpu_limit=50, email=email, pw_hash=generate_password_hash(pw),
                      expiry=(datetime.now() - timedelta(seconds=5)).isoformat(timespec='seconds'))
        DB['panels'][p['id']] = p
        create_default_files(p['id'])
        ensure_ref_code(p)
        referral_reward(p, request.cookies.get(REF_COOKIE), client_ip())
        notify(p, 'Welcome to ' + get_site()['brand'] + '! Add money to your wallet and pick a plan to start hosting.', 'success')
        save_db()
    start_session(p, 'signup')
    return ok(created=True, active=False, name=name, next='/dashboard')


@app.route('/api/auth/login', methods=['POST'])
def api_login():
    wait = locked_for('user')
    if wait:
        return err(f'Too many attempts. Try again in {wait // 60 + 1} min.', 429)
    d = request.get_json(silent=True) or {}
    email = norm_email(d.get('email'))
    pw = str(d.get('password') or '')[:200]
    p = find_panel_by_email(email, password_only=True)
    if not p or not p.get('pw_hash'):
        check_password_hash(_DUMMY_HASH, pw)   # same work either way
        register_fail('user', 8, 300)
        return err('Wrong email or password.', 401)
    if not check_password_hash(p['pw_hash'], pw):
        register_fail('user', 8, 300)
        return err('Wrong email or password.', 401)
    msg = blocked_msg(p)
    if msg:
        return err(msg, 403)
    clear_fails('user')
    start_session(p, 'password')
    return ok(active=panel_state(p) == 'active', next='/dashboard', name=p.get('name', ''))


@app.route('/api/auth/code', methods=['POST'])
def api_login_code():
    wait = locked_for('user')
    if wait:
        return err(f'Too many attempts. Try again in {wait // 60 + 1} min.', 429)
    p = find_panel_by_code((request.get_json(silent=True) or {}).get('code'))
    if not p:
        register_fail('user', 8, 300)
        return err('Invalid registration code.', 401)
    msg = blocked_msg(p)
    if msg:
        return err(msg, 403)
    clear_fails('user')
    start_session(p, 'code')
    return ok(active=panel_state(p) == 'active', next='/dashboard')


@app.route('/api/account')
@account_api
def api_account(p):
    g = p.get('google') or {}
    return ok(name=p.get('name', ''), email=p.get('email', ''), google_email=g.get('email', ''),
              has_password=bool(p.get('pw_hash')), code=p['code'], created=p.get('created'),
              logins=p.get('logins', 0), log=p.get('login_log', [])[:10])


@app.route('/api/account/profile', methods=['POST'])
@account_api
def api_account_profile(p):
    name = re.sub(r'\s+', ' ', str((request.get_json(silent=True) or {}).get('name') or '')).strip()[:40]
    if len(name) < 2:
        return err('Please enter your name.')
    with DATA_LOCK:
        p['name'] = name
        save_db()
    return ok(name=name, msg='Profile updated.')


@app.route('/api/account/password', methods=['POST'])
@account_api
def api_account_password(p):
    wait = locked_for('pwchange')
    if wait:
        return err(f'Too many attempts. Try again in {wait // 60 + 1} min.', 429)
    d = request.get_json(silent=True) or {}
    new = str(d.get('new') or '')
    if len(new) < 6 or len(new) > 72:
        return err('New password must be 6 - 72 characters.')
    with DATA_LOCK:
        if p.get('pw_hash'):
            if not check_password_hash(p['pw_hash'], str(d.get('current') or '')):
                register_fail('pwchange', 6, 600)
                return err('Current password is wrong.')
        else:
            # Google / code account adding email login for the first time
            email = norm_email(d.get('email'))
            if not EMAIL_RE.match(email):
                return err('Enter a valid email to use with your new password.')
            other = find_panel_by_email(email)
            if other and other['id'] != p['id']:
                return err('This email belongs to another account.', 409)
            p['email'] = email
        p['pw_hash'] = generate_password_hash(new)
        notify(p, 'Your password was changed.', 'info')
        save_db()
    clear_fails('pwchange')
    return ok(msg='Password saved.')


@app.route('/api/notifications')
@account_api
def api_notifications(p):
    n = p.get('notifs', [])
    return ok(items=n[:20], unread=sum(1 for x in n if not x.get('read')))


@app.route('/api/notifications/read', methods=['POST'])
@account_api
def api_notifications_read(p):
    with DATA_LOCK:
        for x in p.get('notifs', []):
            x['read'] = True
        save_db()
    return ok()


# =====================================================================
#  Manual payments  (bKash / Nagad / Rocket ... -> user submits TrxID -> admin approves)
# =====================================================================
MANUAL_DEFAULTS = {
    'enabled': True,
    'instructions': 'Send the exact amount to the number shown, then enter the sender number and the Transaction ID. '
                    'Your request is approved by an admin - usually within a few minutes.',
    'methods': [
        {'name': 'bKash', 'number': '', 'type': 'Send Money', 'color': '#e2136e'},
        {'name': 'Nagad', 'number': '', 'type': 'Send Money', 'color': '#f6921e'},
        {'name': 'Rocket', 'number': '', 'type': 'Send Money', 'color': '#8c3494'},
    ],
}


def manual_settings(public=False):
    m = DB.get('settings', {}).get('manual')
    out = json.loads(json.dumps(MANUAL_DEFAULTS))
    if isinstance(m, dict):
        out['enabled'] = bool(m.get('enabled', True))
        if isinstance(m.get('instructions'), str):
            out['instructions'] = m['instructions'][:400]
        if isinstance(m.get('methods'), list):
            out['methods'] = [x for x in m['methods'] if isinstance(x, dict) and str(x.get('name', '')).strip()][:8]
    if public:
        out['methods'] = [x for x in out['methods'] if str(x.get('number', '')).strip()]
        out['enabled'] = out['enabled'] and bool(out['methods'])
    return out


def manual_view(r):
    return {k: r.get(k) for k in ('id', 'kind', 'plan', 'amount', 'method', 'sender', 'trx', 'status',
                                  'created', 'resolved_at', 'reason', 'sid', 'name', 'email')}


def _apply_manual(rec):
    """Credit / activate an approved manual payment. Caller holds DATA_LOCK + save_db()."""
    panel = get_panel(rec.get('sid'))
    if not panel:
        return 'Account no longer exists.'
    cur = wallet_settings()['currency']
    if rec['kind'] == 'topup':
        wallet_credit(panel, rec['amount'], 'topup', 'Added money (' + rec['method'] + ')', rec['id'])
        notify(panel, f"{cur}{rec['amount']:g} was added to your wallet.", 'success')
    else:
        plan = find_plan(rec.get('plan'))
        if not plan:
            return 'Plan no longer exists.'
        apply_plan_to_panel(panel, plan)
        trx_id = new_trx()
        DB.setdefault('payments', {})[trx_id] = {
            'trx_id': trx_id, 'gw_trx_id': rec['trx'], 'sid': panel['id'], 'customer_name': panel.get('name', ''),
            'plan_name': plan['name'], 'amount': rec['amount'], 'status': 'success', 'created': now_iso(),
            'activated_at': now_iso(), 'panel_id': panel['id'], 'code': panel['code'],
            'note': 'Manual payment (' + rec['method'] + ')'}
        notify(panel, f"Your {plan['name']} plan is now active!", 'success')
    return ''


@app.route('/api/manual')
@account_api
def api_manual(p):
    ms = manual_settings(public=True)
    mine = sorted([manual_view(r) for r in DB['manual'].values() if r.get('sid') == p['id']],
                  key=lambda x: x['created'] or '', reverse=True)[:20]
    return ok(enabled=ms['enabled'], methods=ms['methods'], instructions=ms['instructions'], requests=mine)


@app.route('/api/manual/submit', methods=['POST'])
@account_api
def api_manual_submit(p):
    ms = manual_settings(public=True)
    if not ms['enabled']:
        return err('Manual payment is not available right now.')
    wait = locked_for('manual')
    if wait:
        return err(f'Too many requests. Try again in {wait // 60 + 1} min.', 429)
    d = request.get_json(silent=True) or {}
    method = next((m for m in ms['methods'] if m['name'].lower() == str(d.get('method', '')).strip().lower()), None)
    if not method:
        return err('Choose a payment method.')
    trx = re.sub(r'[^A-Za-z0-9]', '', str(d.get('trx') or '')).upper()
    sender = re.sub(r'[^0-9+]', '', str(d.get('sender') or ''))[:20]
    if not 6 <= len(trx) <= 30:
        return err('Enter a valid Transaction ID.')
    if len(sender) < 6:
        return err('Enter the number you paid from.')
    kind = 'plan' if d.get('kind') == 'plan' else 'topup'
    plan_name = ''
    if kind == 'plan':
        plan = find_plan(d.get('plan'))
        if not plan or not (plan.get('amount') or 0) > 0:
            return err('This plan cannot be bought online.')
        amount, plan_name = money(plan['amount']), plan['name']
    else:
        ws = wallet_settings()
        amount = money(d.get('amount'))
        if amount < ws['min_add'] or amount > ws['max_add']:
            return err(f"Enter an amount between {ws['currency']}{ws['min_add']:g} and {ws['currency']}{ws['max_add']:g}.")
    register_fail('manual', 10, 600)
    with DATA_LOCK:
        if any(r.get('trx') == trx and r.get('status') != 'rejected' for r in DB['manual'].values()):
            return err('This Transaction ID was already submitted.', 409)
        if sum(1 for r in DB['manual'].values() if r.get('sid') == p['id'] and r.get('status') == 'pending') >= 5:
            return err('You already have 5 pending requests. Please wait for approval.', 429)
        rid = 'MP' + secrets.token_hex(5).upper()
        DB['manual'][rid] = {'id': rid, 'sid': p['id'], 'name': p.get('name', ''), 'email': p.get('email', ''),
                             'kind': kind, 'plan': plan_name, 'amount': amount, 'method': method['name'],
                             'sender': sender, 'trx': trx, 'status': 'pending', 'created': now_iso(),
                             'resolved_at': None, 'reason': ''}
        notify(p, f"Payment request {rid} submitted - waiting for approval.", 'info')
        save_db()
    return ok(id=rid, msg='Request submitted! You will be notified once it is approved.')


@app.route('/flexx/api/manual')
@admin_api
def admin_manual():
    items = sorted((manual_view(r) for r in DB['manual'].values()), key=lambda x: x['created'] or '', reverse=True)[:300]
    return ok(requests=items, settings=manual_settings(), pending=sum(1 for x in items if x['status'] == 'pending'))


@app.route('/flexx/api/manual/<rid>/<action>', methods=['POST'])
@admin_api
def admin_manual_action(rid, action):
    d = request.get_json(silent=True) or {}
    with DATA_LOCK:
        rec = DB['manual'].get(rid)
        if not rec:
            return err('Not found', 404)
        if rec['status'] != 'pending':
            return err('This request was already ' + rec['status'] + '.')
        if action == 'approve':
            msg = _apply_manual(rec)
            if msg:
                return err(msg)
            rec['status'] = 'approved'
        elif action == 'reject':
            rec['status'] = 'rejected'
            rec['reason'] = str(d.get('reason') or '')[:120]
            panel = get_panel(rec['sid'])
            if panel:
                notify(panel, f"Payment request {rid} was rejected." + (' Reason: ' + rec['reason'] if rec['reason'] else ''), 'error')
        else:
            return err('Unknown action', 400)
        rec['resolved_at'] = now_iso()
        save_db()
    return ok(request=manual_view(rec))


@app.route('/flexx/api/manual_settings', methods=['POST'])
@admin_api
def admin_manual_settings():
    d = request.get_json(silent=True) or {}
    methods = []
    for x in (d.get('methods') or [])[:8]:
        if isinstance(x, dict) and str(x.get('name', '')).strip():
            col = str(x.get('color') or '#8b5cf6').strip()
            methods.append({'name': str(x['name']).strip()[:20], 'number': str(x.get('number', '')).strip()[:40],
                            'type': str(x.get('type', 'Send Money')).strip()[:24],
                            'color': col if re.fullmatch(r'#[0-9a-fA-F]{6}', col) else '#8b5cf6'})
    with DATA_LOCK:
        DB['settings']['manual'] = {'enabled': bool(d.get('enabled', True)), 'methods': methods,
                                    'instructions': str(d.get('instructions') or '')[:400]}
        save_db()
    return ok(settings=manual_settings())


@app.route('/flexx/api/panels/<sid>/password', methods=['POST'])
@admin_api
def admin_set_password(sid):
    pn = get_panel(sid)
    if not pn:
        return err('Not found', 404)
    d = request.get_json(silent=True) or {}
    pw = str(d.get('password') or '')
    if len(pw) < 6 or len(pw) > 72:
        return err('Password must be 6 - 72 characters.')
    email = norm_email(d.get('email')) if d.get('email') else ''
    with DATA_LOCK:
        if email:
            if not EMAIL_RE.match(email):
                return err('Invalid email.')
            other = find_panel_by_email(email)
            if other and other['id'] != sid:
                return err('This email belongs to another account.', 409)
            pn['email'] = email
        if not pn.get('email'):
            return err('This account has no email yet - enter one too.')
        pn['pw_hash'] = generate_password_hash(pw)
        save_db()
    return ok(msg='Password set.')


@app.route('/flexx/api/broadcast', methods=['POST'])
@admin_api
def admin_broadcast():
    text = str((request.get_json(silent=True) or {}).get('text') or '').strip()[:220]
    if not text:
        return err('Write a message first.')
    with DATA_LOCK:
        n = 0
        for pn in DB['panels'].values():
            if not pn.get('banned'):
                notify(pn, text, 'info')
                n += 1
        save_db()
    return ok(sent=n)


def _money_in():
    """[(datetime, amount)] of real money received (online + manual), newest data only."""
    rows = []
    for r in DB.get('payments', {}).values():
        if r.get('status') == 'success' and (r.get('amount') or 0) > 0 and r.get('note') != 'Paid from wallet' and r.get('kind') != 'wallet':
            t = parse_dt(r.get('activated_at') or r.get('created'))
            if t:
                rows.append((t, money(r['amount'])))
    for r in DB.get('manual', {}).values():
        if r.get('status') == 'approved' and r.get('kind') == 'topup':
            t = parse_dt(r.get('resolved_at') or r.get('created'))
            if t:
                rows.append((t, money(r['amount'])))
    return rows


def revenue_stats():
    rows = _money_in()
    today = datetime.now().date()
    days = [(today - timedelta(days=i)) for i in range(6, -1, -1)]
    daily = [money(sum(a for t, a in rows if t.date() == d)) for d in days]
    return {'total': money(sum(a for _, a in rows)), 'today': daily[-1], 'week': money(sum(daily)),
            'labels': [d.strftime('%a') for d in days], 'daily': daily,
            'pending': sum(1 for r in DB.get('manual', {}).values() if r.get('status') == 'pending'),
            'accounts': sum(1 for x in DB['panels'].values() if x.get('email') or x.get('google')),
            'wallets': money(sum(money(x.get('wallet', 0)) for x in DB['panels'].values()))}


# =====================================================================
#  Referrals  (each referred NEW user = reward credited to the referrer's wallet)
# =====================================================================
REF_COOKIE = 'fx_ref'
REF_DEFAULTS = {'enabled': True, 'reward': 2.0}


def referral_settings():
    r = DB.get('settings', {}).get('referral')
    out = dict(REF_DEFAULTS)
    if isinstance(r, dict):
        out['enabled'] = bool(r.get('enabled', True))
        out['reward'] = max(0.0, money(r.get('reward', out['reward'])))
    return out


def norm_ref(raw):
    return re.sub(r'[^A-Z0-9]', '', str(raw or '').upper())[:12]


def ensure_ref_code(panel):
    """Give a panel its own referral code. Caller holds DATA_LOCK and calls save_db()."""
    if not panel.get('ref_code'):
        used = {x.get('ref_code') for x in DB['panels'].values()}
        while True:
            c = ''.join(secrets.choice(CODE_ALPHABET) for _ in range(7))
            if c not in used:
                panel['ref_code'] = c
                break
    return panel['ref_code']


def find_panel_by_ref(raw):
    n = norm_ref(raw)
    if not n:
        return None
    for x in DB['panels'].values():
        if x.get('ref_code') == n:
            return x
    return None


def _set_ref_cookie(resp, raw):
    n = norm_ref(raw)
    if n and find_panel_by_ref(n):
        resp.set_cookie(REF_COOKIE, n, max_age=30 * 86400, httponly=True, samesite='Lax')


def referral_reward(new_pn, ref_code, ip):
    """Credit the referrer once for a brand-new panel. Caller holds DATA_LOCK and calls save_db()."""
    rs = referral_settings()
    if not rs['enabled'] or rs['reward'] <= 0 or not ref_code:
        return False
    ref = find_panel_by_ref(ref_code)
    if not ref or ref['id'] == new_pn['id'] or panel_state(ref) == 'banned' or new_pn.get('referred_by'):
        return False
    seen = DB.setdefault('ref_ips', {})
    key = ref['id'] + ':' + (ip or '')
    if ip and key in seen:  # same connection already counted for this referrer
        return False
    if ip:
        seen[key] = now_iso()
    new_pn['referred_by'] = ref['id']
    wallet_credit(ref, rs['reward'], 'referral', 'Referral bonus', new_pn['id'])
    ref['ref_count'] = int(ref.get('ref_count', 0)) + 1
    ref['ref_earned'] = money(money(ref.get('ref_earned', 0)) + rs['reward'])
    log = ref.setdefault('ref_log', [])
    log.insert(0, {'t': now_iso(), 'amount': rs['reward'], 'who': 'New user #' + str(ref['ref_count'])})
    del log[50:]
    return True


@app.route('/api/referral')
@account_api
def api_referral(p):
    with DATA_LOCK:
        code = ensure_ref_code(p)
        save_db()
        rs = referral_settings()
        return ok(code=code, link=request.host_url.rstrip('/') + '/r/' + code, enabled=rs['enabled'], reward=rs['reward'],
                  count=int(p.get('ref_count', 0)), earned=money(p.get('ref_earned', 0)),
                  log=p.get('ref_log', [])[:30], currency=wallet_settings()['currency'])


@app.route('/flexx/api/referrals')
@admin_api
def admin_referrals():
    rows = [x for x in DB['panels'].values() if x.get('ref_count')]
    rows.sort(key=lambda x: x.get('ref_count', 0), reverse=True)
    top = [{'id': x['id'], 'name': x.get('name') or 'Unnamed', 'code': x['code'], 'count': int(x.get('ref_count', 0)),
            'earned': money(x.get('ref_earned', 0))} for x in rows[:50]]
    return ok(settings=referral_settings(), top=top,
              stats={'referrers': len(rows), 'referrals': sum(int(x.get('ref_count', 0)) for x in rows),
                     'paid': money(sum(money(x.get('ref_earned', 0)) for x in rows))})


@app.route('/flexx/api/referral_settings', methods=['POST'])
@admin_api
def admin_referral_settings():
    d = request.get_json(silent=True) or {}
    reward = money(d.get('reward', 2))
    if reward < 0 or reward > 100000:
        return err('Enter a valid reward amount.', 400)
    with DATA_LOCK:
        DB['settings']['referral'] = {'enabled': bool(d.get('enabled', True)), 'reward': reward}
        save_db()
    return ok(settings=referral_settings())


# ---- user side ------------------------------------------------------

@app.route('/api/wallet')
@account_api
def api_wallet(p):
    ws = wallet_settings()
    return ok(balance=money(p.get('wallet', 0)), history=p.get('wallet_log', [])[:40], currency=ws['currency'],
              min_add=ws['min_add'], max_add=ws['max_add'], gateway=gateway_configured())


@app.route('/api/wallet/topup', methods=['POST'])
@account_api_google
def api_wallet_topup(p):
    ws = wallet_settings()
    d = request.get_json(silent=True) or {}
    amount = money(d.get('amount'))
    if amount < ws['min_add'] or amount > ws['max_add']:
        return err(f"Enter an amount between {ws['currency']}{ws['min_add']:g} and {ws['currency']}{ws['max_add']:g}.", 400)
    if not gateway_configured():
        return err('Online payment is not available right now. Use a redeem code or contact support.', 400)
    trx_id = new_trx()
    redirect_url = url_for('pay_callback', trx=trx_id, _external=True)
    okc, res = gateway_create_payment(amount, trx_id, p.get('name'), redirect_url)
    if not okc:
        return err(res, 502)
    with DATA_LOCK:
        DB.setdefault('payments', {})[trx_id] = {
            'trx_id': trx_id, 'gw_trx_id': res['gw_trx_id'], 'sid': p['id'], 'customer_name': p.get('name', ''),
            'plan_name': 'Wallet top-up', 'kind': 'topup', 'amount': amount, 'status': 'pending',
            'created': now_iso(), 'panel_id': None, 'code': None,
        }
        save_db()
    return ok(payment_url=res['payment_url'])


@app.route('/api/wallet/redeem', methods=['POST'])
@account_api_google
def api_wallet_redeem(p):
    wait = locked_for('redeem')
    if wait:
        return err(f'Too many wrong codes. Try again in {wait // 60 + 1} min.', 429)
    d = request.get_json(silent=True) or {}
    key = norm_redeem(d.get('code'))
    with DATA_LOCK:
        r = DB['redeem'].get(key) if key else None
        if not r:
            register_fail('redeem', 8, 600)
            return err('Invalid redeem code.', 400)
        exp = parse_dt(r.get('expires'))
        if not r.get('active', True):
            return err('This code has been disabled.', 400)
        if exp and exp < datetime.now():
            return err('This code has expired.', 400)
        used = r.setdefault('used', [])
        if len(used) >= int(r.get('max_uses', 1)):
            return err('This code has already been fully used.', 400)
        if any(u.get('sid') == p['id'] for u in used):
            return err('You have already used this code.', 400)
        amt = money(r.get('amount', 0))
        used.append({'sid': p['id'], 'name': p.get('name', ''), 'at': now_iso()})
        wallet_credit(p, amt, 'redeem', 'Redeem code ' + fmt_redeem(key), key)
        save_db()
        clear_fails('redeem')
        bal = money(p.get('wallet', 0))
    return ok(amount=amt, balance=bal, msg=f"{wallet_settings()['currency']}{amt:g} added to your wallet!")


# ---- admin side -----------------------------------------------------

@app.route('/flexx/api/redeem', methods=['GET'])
@admin_api
def admin_redeem_list():
    items = [redeem_view(k, r) for k, r in DB['redeem'].items()]
    items.sort(key=lambda x: x['created'] or '', reverse=True)
    redeemed = sum(money(r.get('amount', 0)) * len(r.get('used', [])) for r in DB['redeem'].values())
    st = {'total_balance': money(sum(money(x.get('wallet', 0)) for x in DB['panels'].values())),
          'codes': len(items), 'active_codes': sum(1 for x in items if x['status'] == 'active'),
          'redeemed_total': money(redeemed),
          'wallets': sum(1 for x in DB['panels'].values() if money(x.get('wallet', 0)) > 0)}
    return ok(codes=items[:500], stats=st, settings=wallet_settings())


@app.route('/flexx/api/redeem', methods=['POST'])
@admin_api
def admin_redeem_create():
    d = request.get_json(silent=True) or {}
    amount = money(d.get('amount'))
    if amount <= 0 or amount > 100000:
        return err('Enter a valid amount.', 400)
    count = clamp(d.get('count', 1), 1, 100, 1)
    max_uses = clamp(d.get('max_uses', 1), 1, 100000, 1)
    days = clamp(d.get('expiry_days', 0), 0, 3650, 0)
    note = str(d.get('note', ''))[:60]
    custom = norm_redeem(d.get('custom'))
    out = []
    with DATA_LOCK:
        if custom:
            if len(custom) < 4 or len(custom) > 20:
                return err('Custom code must be 4-20 letters/numbers.', 400)
            if custom in DB['redeem']:
                return err('That code already exists.', 400)
            count = 1
        for _ in range(count):
            key = custom or new_redeem_code()
            DB['redeem'][key] = {
                'code': fmt_redeem(key), 'amount': amount, 'max_uses': max_uses, 'used': [],
                'created': now_iso(), 'active': True, 'note': note,
                'expires': (datetime.now() + timedelta(days=days)).isoformat(timespec='seconds') if days else None}
            out.append(redeem_view(key, DB['redeem'][key]))
        save_db()
    return ok(codes=out)


@app.route('/flexx/api/redeem/<key>', methods=['PUT'])
@admin_api
def admin_redeem_update(key):
    d = request.get_json(silent=True) or {}
    with DATA_LOCK:
        r = DB['redeem'].get(key)
        if not r:
            return err('Not found', 404)
        if 'active' in d:
            r['active'] = bool(d['active'])
        save_db()
        return ok(code=redeem_view(key, r))


@app.route('/flexx/api/redeem/<key>', methods=['DELETE'])
@admin_api
def admin_redeem_delete(key):
    with DATA_LOCK:
        DB['redeem'].pop(key, None)
        save_db()
    return ok()


@app.route('/flexx/api/panels/<sid>/wallet', methods=['GET', 'POST'])
@admin_api
def admin_panel_wallet(sid):
    with DATA_LOCK:
        pn = get_panel(sid)
        if not pn:
            return err('Not found', 404)
        if request.method == 'GET':
            return ok(balance=money(pn.get('wallet', 0)), history=pn.get('wallet_log', [])[:50])
        d = request.get_json(silent=True) or {}
        amt = money(d.get('amount'))
        if amt == 0 or abs(amt) > 1000000:
            return err('Enter an amount (use a minus sign to deduct).', 400)
        if money(pn.get('wallet', 0)) + amt < 0:
            return err('Balance cannot go below zero.', 400)
        wallet_credit(pn, amt, 'admin', str(d.get('note') or ('Added by admin' if amt > 0 else 'Deducted by admin')))
        save_db()
        return ok(balance=pn['wallet'])


@app.route('/flexx/api/wallet_settings', methods=['POST'])
@admin_api
def admin_wallet_settings():
    d = request.get_json(silent=True) or {}
    mn, mx = money(d.get('min_add', 10)), money(d.get('max_add', 10000))
    if mn <= 0 or mx < mn:
        return err('Minimum must be above 0 and not larger than the maximum.', 400)
    with DATA_LOCK:
        DB['settings']['wallet'] = {'min_add': mn, 'max_add': mx, 'currency': str(d.get('currency') or '৳')[:3]}
        save_db()
    return ok(settings=wallet_settings())


@app.route('/buy/<plan_name>')
def buy_plan_public(plan_name):
    site = get_site()
    plan = find_plan(plan_name)
    if not plan:
        return redirect(url_for('index') + '#pricing')
    # Google sign-in is mandatory before buying ANY plan (free or paid) -
    # no more anonymous/guest checkout. Send them to sign in first, then
    # they land back on the pricing section already signed in.
    p = current_panel()
    if not p:
        return redirect(url_for('login') + '?tab=signup')
    if not (plan.get('amount') or 0) > 0:
        if not is_free_plan(plan):
            return redirect(url_for('index') + '#pricing')
        okf, res = claim_free_plan(plan, p)
        if not okf:
            return render_template('payment.html', site=site, state='error', message=res)
        return render_template('payment.html', site=site, state='success', payment=res, free=True)
    if not gateway_configured():
        return render_template('payment.html', site=site, state='error',
                               message='Payment gateway is not configured yet. Please contact support.')
    trx_id = new_trx()
    redirect_url = url_for('pay_callback', trx=trx_id, _external=True)
    okc, res = gateway_create_payment(plan['amount'], trx_id, p.get('name') or 'FLEXX user', redirect_url)
    if not okc:
        return render_template('payment.html', site=site, state='error', message=res)
    with DATA_LOCK:
        DB.setdefault('payments', {})[trx_id] = {
            'trx_id': trx_id, 'gw_trx_id': res['gw_trx_id'], 'sid': p['id'], 'customer_name': p.get('name', ''),
            'plan_name': plan['name'], 'amount': plan['amount'], 'status': 'pending',
            'created': now_iso(), 'panel_id': None, 'code': None,
            'ref': request.cookies.get(REF_COOKIE, ''), 'ip': client_ip(),
        }
        save_db()
    return redirect(res['payment_url'])


@app.route('/pay/callback')
def pay_callback():
    site = get_site()
    raw = request.args.get('trx') or request.args.get('trx_id') or ''
    # some gateways append "?invoice_id=.." to a URL that already has a query string
    trx_id = raw.split('?')[0].split('&')[0]
    inv = request.args.get('invoice_id') or request.args.get('invoiceId') or ''
    if not inv and 'invoice_id=' in raw:
        inv = raw.split('invoice_id=')[-1].split('&')[0]
    with DATA_LOCK:
        rec = DB.get('payments', {}).get(trx_id)
        if not rec:
            return render_template('payment.html', site=site, state='error',
                                   message='Payment record not found. If money was deducted, contact support.')
        if rec['status'] == 'success':
            return render_template('payment.html', site=site, state='success', payment=rec)
        if inv:
            rec['gw_trx_id'] = inv
        if gateway_verify_payment(trx_id, rec.get('gw_trx_id')):
            _activate_payment(rec)
            save_db()
            return render_template('payment.html', site=site, state='success', payment=rec)
        save_db()
    return render_template('payment.html', site=site, state='pending', payment=rec)


# ---- public bot API (for your Telegram bot) -------------------------

@app.route('/api/create', methods=['GET'])
def api_create_panel():
    key = DB['settings'].get('api_key', '')
    if not key:
        return err('Public API is disabled. Generate an API key in /flexx -> Settings.', 403)
    if not hmac.compare_digest(key, request.args.get('key', '')):
        return err('Invalid API key.', 403)
    a = request.args
    p = new_panel()
    apply_panel_fields(p, {
        'name': a.get('name', ''), 'plan': a.get('plan', 'API'),
        'max_files': a.get('files', 3), 'ram_mb': parse_mb(a.get('ram', '1GB'), 1024),
        'disk_mb': parse_mb(a.get('disk', '1GB'), 1024), 'cpu_limit': a.get('cpu', 30),
        'days': a.get('days', 3)}, creating=True)
    with DATA_LOCK:
        DB['panels'][p['id']] = p
        save_db()
    create_default_files(p['id'])
    return ok(msg='Panel created successfully!', code=p['code'], server_id=p['id'],
              max_files=p['max_files'], ram=f"{p['ram_mb']}MB", disk=f"{p['disk_mb']}MB",
              cpu_limit=p['cpu_limit'], validity=f"{a.get('days', 3)} days",
              expiry_date=(p['expiry'] or '')[:10],
              full_url=request.host_url.rstrip('/') + '/login?code=' + p['code'])


# =====================================================================
#  User API
# =====================================================================

def runnable(name):
    return os.path.splitext(name)[1].lower() in RUNNERS


def srv_api(fn):
    """user_api + loads the server given as ?server= / json.server / form.server"""
    from functools import wraps

    @wraps(fn)
    def wrapper(p, *a, **kw):
        sid = request.args.get('server') or request.form.get('server') or (request.get_json(silent=True) or {}).get('server') or ''
        srv = get_srv(p, str(sid))
        if not srv:
            return err('Server not found.', 404)
        return fn(p, srv, *a, **kw)
    return user_api(wrapper)


@app.route('/api/stats')
@user_api
def api_stats(p):
    sid = p['id']
    views = [server_view(s, RUN.get((sid, s['id']))) for s in p.get('servers', [])]
    alive = alive_entries(sid)
    return ok(
        servers=views,
        totals={'running': len(alive), 'servers': len(views), 'max_servers': p['max_files'],
                'cpu': round(sum(e.get('cpu', 0) for e in alive.values()), 1),
                'ram_mb': round(sum(e.get('rss', 0) for e in alive.values()) / MB, 1), 'ram_limit': p['ram_mb'],
                'disk_mb': round(disk_used(sid) / MB, 1), 'disk_limit': p['disk_mb'],
                'cpu_limit': p['cpu_limit']},
        days_left=days_left(p))


# ---- server CRUD -----------------------------------------------------

@app.route('/api/servers', methods=['POST'])
@user_api
def api_server_create(p):
    d = request.get_json(silent=True) or {}
    name = str(d.get('name', '')).strip()[:40]
    lang = d.get('language', 'python')
    if lang not in STARTERS:
        lang = 'python'
    if not name:
        return err('Give your server a name.')
    if len(p['servers']) >= p['max_files']:
        return err(f'Server limit reached: your plan allows {p["max_files"]} server(s).')
    try:
        main = clean_name(d.get('main_file') or STARTERS[lang][0])
    except PathError as e:
        return err(str(e))
    if not runnable(main):
        return err('Main file must end with .py, .js or .sh')
    good, _ = quota_ok(p, 4096)
    if not good:
        return err('Disk quota exceeded.')
    srv = {'id': uuid.uuid4().hex[:8], 'name': name, 'language': lang, 'main_file': main,
           'requirements_file': 'requirements.txt' if lang == 'python' else '',
           'auto_install': lang == 'python', 'auto_restart': True, 'created': now_iso()}
    root = srv_dir(p['id'], srv)
    mp = os.path.join(root, main)
    if not os.path.exists(mp):
        with open(mp, 'w', encoding='utf-8') as f:
            f.write(STARTERS[lang][1] if main == STARTERS[lang][0] or not d.get('empty') else '')
    if lang == 'python':
        rq = os.path.join(root, 'requirements.txt')
        if not os.path.exists(rq):
            with open(rq, 'w', encoding='utf-8') as f:
                f.write('# Add your pip packages here\n')
    with DATA_LOCK:
        p['servers'].append(srv)
        save_db()
    return ok(server=server_view(srv, None))


@app.route('/api/servers/<srv_id>', methods=['PUT'])
@user_api
def api_server_update(p, srv_id):
    srv = get_srv(p, srv_id)
    if not srv:
        return err('Server not found.', 404)
    d = request.get_json(silent=True) or {}
    with DATA_LOCK:
        if 'name' in d:
            n = str(d['name']).strip()[:40]
            if not n:
                return err('Name cannot be empty.')
            srv['name'] = n
        if 'main_file' in d:
            try:
                path, rel = sp(p, srv, d['main_file'])
            except PathError as e:
                return err(str(e))
            if not rel or not runnable(rel):
                return err('Main file must be a .py, .js or .sh file.')
            srv['main_file'] = rel
        if 'requirements_file' in d:
            r = str(d['requirements_file']).strip()[:120]
            if r:
                try:
                    sp(p, srv, r)
                except PathError:
                    return err('Invalid requirements path.')
            srv['requirements_file'] = r
        if 'auto_install' in d:
            srv['auto_install'] = bool(d['auto_install'])
        if 'auto_restart' in d:
            srv['auto_restart'] = bool(d['auto_restart'])
        save_db()
    return ok(server=server_view(srv, RUN.get((p['id'], srv_id))))


@app.route('/api/servers/<srv_id>', methods=['DELETE'])
@user_api
def api_server_delete(p, srv_id):
    srv = get_srv(p, srv_id)
    if not srv:
        return err('Server not found.', 404)
    stop_script(p['id'], srv_id)
    wait_stopped(p['id'], srv_id)
    with DATA_LOCK:
        p['servers'] = [s for s in p['servers'] if s['id'] != srv_id]
        save_db()
    shutil.rmtree(os.path.join(server_dir(p['id']), srv_id), ignore_errors=True)
    RUN.pop((p['id'], srv_id), None)
    try:
        os.remove(log_path(p['id'], srv_id))
    except OSError:
        pass
    _DISK_CACHE.pop(p['id'], None)
    return ok()


# ---- run control -----------------------------------------------------

@app.route('/api/run', methods=['POST'])
@srv_api
def api_run(p, srv):
    good, msg = start_script(p, srv)
    return ok(msg=msg) if good else err(msg)


@app.route('/api/stop', methods=['POST'])
@srv_api
def api_stop(p, srv):
    if not stop_script(p['id'], srv['id']):
        return err('Not running.')
    return ok(msg='Stopped')


@app.route('/api/restart', methods=['POST'])
@srv_api
def api_restart(p, srv):
    stop_script(p['id'], srv['id'])
    wait_stopped(p['id'], srv['id'])
    good, msg = start_script(p, srv)
    return ok(msg='Restarted') if good else err(msg)


@app.route('/api/stop_all', methods=['POST'])
@user_api
def api_stop_all(p):
    return ok(stopped=stop_all(p['id']))


@app.route('/api/logs')
@srv_api
def api_logs(p, srv):
    lp = log_path(p['id'], srv['id'])
    offset = clamp(request.args.get('offset', 0), 0, 1 << 40, 0)
    if not os.path.exists(lp):
        return ok(logs='', offset=0, reset=offset > 0)
    size = os.path.getsize(lp)
    reset = offset > size
    if reset:
        offset = 0
    if size - offset > 200_000:
        offset = size - 200_000
    with open(lp, 'rb') as f:
        f.seek(offset)
        chunk = f.read(size - offset)
    return ok(logs=chunk.decode('utf-8', errors='replace'), offset=offset + len(chunk), reset=reset)


@app.route('/api/clear_logs', methods=['POST'])
@srv_api
def api_clear_logs(p, srv):
    try:
        open(log_path(p['id'], srv['id']), 'w').close()
    except OSError:
        pass
    return ok()


_PIP_CMD_RE = re.compile(r'(^|[;&|\n]\s*)(?:python3?\s+-m\s+pip3?|py\s+-m\s+pip3?|pip3?)(?=\s+install\b)', re.I)


def _is_pip_install(cmd):
    return bool(_PIP_CMD_RE.search(cmd))


@app.route('/api/command', methods=['POST'])
@srv_api
def api_command(p, srv):
    cmd = str((request.get_json(silent=True) or {}).get('cmd', '')).strip()
    if not cmd or len(cmd) > 4000:
        return err('Enter a command (max 4000 chars).')
    root = srv_dir(p['id'], srv)
    env = _pip_env()
    pip_cmd = _is_pip_install(cmd)
    if pip_cmd:
        # Make `pip install x` install into the SAME python that runs the servers, and work on
        # "externally-managed" (PEP 668) hosts - plain `pip` often points somewhere else.
        cmd = _PIP_CMD_RE.sub(lambda m: m.group(1) + '"%s" -m pip' % sys.executable, cmd)
    kw = {}
    if sys.platform != 'win32':
        kw['start_new_session'] = True
    try:
        proc = subprocess.Popen(cmd, shell=True, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, text=True, encoding='utf-8', errors='replace',
                                env=env, **kw)
        limit = 600 if pip_cmd else 60
        try:
            out, _ = proc.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            kill_tree(proc, grace=1)
            out, _ = proc.communicate()
            out = (out or '') + f'\n[timeout: command stopped after {limit}s]'
        _DISK_CACHE.pop(p['id'], None)
        if pip_cmd and proc.returncode == 0:
            _forget_installed(p, srv, cmd)
            out = (out or '') + '\n[OK] Installed. Restart the server to use it.'
        return ok(output=(out or '')[-8000:], exit_code=proc.returncode)
    except Exception as ex:  # noqa
        return err(str(ex))


def _norm_pkg(n):
    return re.sub(r'[-_.]+', '-', (n or '').strip().lower())


def _forget_installed(p, srv, cmd):
    """After a manual `pip install` succeeded, drop those packages from the 'failed' list."""
    try:
        path = _req_report_path(p, srv)
        data = json.load(open(path, encoding='utf-8'))
    except (OSError, ValueError):
        return
    words = {_norm_pkg(_spec_name(w.strip('"\''))) for w in re.split(r'\s+', cmd) if w and not w.startswith('-')}
    data['failed'] = [f for f in data.get('failed', []) if _norm_pkg(f.get('name')) not in words]
    try:
        json.dump(data, open(path, 'w', encoding='utf-8'))
    except OSError:
        pass


def _dist_installed(name):
    try:
        import importlib.metadata as im
        im.version(name)
        return True
    except Exception:  # noqa
        return False


@app.route('/api/install_report')
@srv_api
def api_install_report(p, srv):
    """What still has to be installed by hand, with ready-to-paste commands (console -> View Log)."""
    root = srv_dir(p['id'], srv)
    local = _local_module_names(root)
    sep = ' & ' if sys.platform == 'win32' else ' ; '
    items, seen = [], set()

    def add(name, spec, status, note=''):
        k = _norm_pkg(name)
        if not k or k in seen:
            return
        seen.add(k)
        cmd = f'pip install {spec}' if re.fullmatch(r'[\w.\-\[\]=<>!~,; ]+', spec) else f'pip install "{spec}"'
        items.append({'name': name, 'spec': spec, 'cmd': cmd, 'status': status, 'note': note})

    # 1) packages the auto-install tried and could not install
    try:
        rep = json.load(open(_req_report_path(p, srv), encoding='utf-8'))
    except (OSError, ValueError):
        rep = {}
    for f in rep.get('failed', []):
        if f.get('reason') == 'not_found':
            note = 'Not on PyPI - probably your own file/module (upload it) or a wrong name'
            add(f['name'], f['spec'], 'not_found', note)
        else:
            add(f['name'], f['spec'], 'failed', 'Install error - try the command again')
    # 2) modules the script crashed on ("No module named 'x'") in the log
    lp = log_path(p['id'], srv['id'])
    try:
        with open(lp, 'rb') as fh:
            fh.seek(0, 2)
            sz = fh.tell()
            fh.seek(max(0, sz - 200_000))
            tail = fh.read().decode('utf-8', errors='replace')
    except OSError:
        tail = ''
    import importlib.util
    for m in re.findall(r"No module named ['\"]([\w.]+)['\"]", tail):
        top = m.split('.')[0]
        if top in _STDLIB or top in local or top.lower() in _PIP_NAME_SKIP:
            continue
        try:
            if importlib.util.find_spec(top) is not None:
                continue            # installed since - stale log line
        except Exception:  # noqa
            pass
        add(_PIP_NAME_FIXES.get(top.lower(), top), _PIP_NAME_FIXES.get(top.lower(), top), 'missing',
            f"Script crashed: No module named '{top}'")
    # 3) everything in requirements.txt that is not installed yet / already installed
    req = (srv.get('requirements_file') or '').strip() or 'requirements.txt'
    done = []
    try:
        req_path, _ = sp(p, srv, req)
        specs, _opts = _parse_requirements(req_path)
    except PathError:
        specs = []
    for spec in specs:
        name = _spec_name(spec)
        if _norm_pkg(name) in seen:
            continue
        if _dist_installed(name):
            done.append({'name': name, 'spec': spec})
        else:
            add(name, spec, 'pending', 'Listed in requirements.txt but not installed yet')
    todo = [i for i in items if i['status'] != 'not_found']
    return ok(items=items, installed=done, requirements_file=req,
              all_cmd=sep.join(i['cmd'] for i in todo))


# ---- auto dependency detection ----------------------------------------
# Scans a server's own .py files for `import` statements and figures out, on
# its own, which pip packages they need - so uploading / extracting / pulling
# in code is enough; the user never has to hand-write or edit requirements.txt
# or flip "Auto-install" on themselves.

# A handful of import names don't match their pip package name at all.
_PIP_NAME_FIXES = {
    'pil': 'Pillow', 'cv2': 'opencv-python', 'yaml': 'PyYAML', 'bs4': 'beautifulsoup4',
    'dotenv': 'python-dotenv', 'dateutil': 'python-dateutil', 'crypto': 'pycryptodome',
    'cryptodome': 'pycryptodome', 'jwt': 'PyJWT', 'discord': 'discord.py',
    'telebot': 'pyTelegramBotAPI', 'telegram': 'python-telegram-bot', 'nacl': 'PyNaCl',
    'docx': 'python-docx', 'pptx': 'python-pptx', 'fitz': 'PyMuPDF', 'sklearn': 'scikit-learn',
    'mysqldb': 'mysqlclient', 'psycopg2': 'psycopg2-binary', 'serial': 'pyserial',
    'usb': 'pyusb', 'cairo': 'pycairo', 'gi': 'PyGObject', 'openssl': 'pyOpenSSL',
    'socketio': 'python-socketio', 'engineio': 'python-engineio', 'flask_cors': 'Flask-Cors',
    'flask_sqlalchemy': 'Flask-SQLAlchemy', 'flask_migrate': 'Flask-Migrate',
    'flask_login': 'Flask-Login', 'flask_wtf': 'Flask-WTF', 'jose': 'python-jose',
    'magic': 'python-magic', 'ldap3': 'ldap3', 'markdown2': 'markdown2', 'pymysql': 'PyMySQL',
}
# Names that are ambiguous (many unrelated pip packages share this import root) or are
# virtually always pre-installed / OS-specific - never guess-install these.
_PIP_NAME_SKIP = {
    'google', 'win32com', 'win32api', 'win32con', 'win32gui', 'win32file', 'pywintypes',
    'pythoncom', 'tkinter', '_tkinter', 'test', 'setuptools', 'pip', 'pkg_resources',
}
try:
    _STDLIB = set(sys.stdlib_module_names) | {'__future__'}
except AttributeError:  # Python < 3.10 on the host running this panel
    _STDLIB = {
        'abc', 'aifc', 'argparse', 'array', 'ast', 'asynchat', 'asyncio', 'asyncore', 'atexit',
        'audioop', 'base64', 'bdb', 'binascii', 'bisect', 'builtins', 'bz2', 'calendar', 'cgi',
        'cgitb', 'chunk', 'cmath', 'cmd', 'code', 'codecs', 'codeop', 'collections', 'colorsys',
        'compileall', 'concurrent', 'configparser', 'contextlib', 'contextvars', 'copy',
        'copyreg', 'cProfile', 'crypt', 'csv', 'ctypes', 'curses', 'dataclasses', 'datetime',
        'dbm', 'decimal', 'difflib', 'dis', 'distutils', 'doctest', 'email', 'encodings',
        'ensurepip', 'enum', 'errno', 'faulthandler', 'fcntl', 'filecmp', 'fileinput',
        'fnmatch', 'fractions', 'ftplib', 'functools', 'gc', 'getopt', 'getpass', 'gettext',
        'glob', 'graphlib', 'grp', 'gzip', 'hashlib', 'heapq', 'hmac', 'html', 'http', 'idlelib',
        'imaplib', 'imghdr', 'imp', 'importlib', 'inspect', 'io', 'ipaddress', 'itertools',
        'json', 'keyword', 'lib2to3', 'linecache', 'locale', 'logging', 'lzma', 'mailbox',
        'mailcap', 'marshal', 'math', 'mimetypes', 'mmap', 'modulefinder', 'msilib', 'msvcrt',
        'multiprocessing', 'netrc', 'nis', 'nntplib', 'numbers', 'operator', 'optparse', 'os',
        'ossaudiodev', 'pathlib', 'pdb', 'pickle', 'pickletools', 'pipes', 'pkgutil',
        'platform', 'plistlib', 'poplib', 'posix', 'posixpath', 'pprint', 'profile', 'pstats',
        'pty', 'pwd', 'py_compile', 'pyclbr', 'pydoc', 'queue', 'quopri', 'random', 're',
        'readline', 'reprlib', 'resource', 'rlcompleter', 'runpy', 'sched', 'secrets',
        'select', 'selectors', 'shelve', 'shlex', 'shutil', 'signal', 'site', 'smtpd',
        'smtplib', 'sndhdr', 'socket', 'socketserver', 'spwd', 'sqlite3', 'ssl', 'stat',
        'statistics', 'string', 'stringprep', 'struct', 'subprocess', 'sunau', 'symtable',
        'sys', 'sysconfig', 'syslog', 'tabnanny', 'tarfile', 'telnetlib', 'tempfile', 'termios',
        'textwrap', 'threading', 'time', 'timeit', 'tkinter', 'token', 'tokenize', 'tomllib',
        'trace', 'traceback', 'tracemalloc', 'tty', 'turtle', 'turtledemo', 'types', 'typing',
        'unicodedata', 'unittest', 'urllib', 'uu', 'uuid', 'venv', 'warnings', 'wave',
        'weakref', 'webbrowser', 'winreg', 'winsound', 'wsgiref', 'xdrlib', 'xml', 'xmlrpc',
        'zipapp', 'zipfile', 'zipimport', 'zlib', 'zoneinfo', '__future__',
    }


def _scan_py_imports(root):
    """Every top-level module name imported by any .py file under root (bounded)."""
    mods, scanned = set(), 0
    for dp, dn, fn in os.walk(root):
        dn[:] = [x for x in dn if x not in ('__pycache__', 'node_modules', '.git', 'venv', '.venv', '.flexx')]
        for f in fn:
            if not f.endswith('.py'):
                continue
            scanned += 1
            if scanned > 400:
                return mods
            try:
                with open(os.path.join(dp, f), 'r', encoding='utf-8', errors='ignore') as fh:
                    tree = ast.parse(fh.read())
            except (SyntaxError, ValueError, RecursionError, OSError):
                continue
            guarded = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Try):
                    catches = False
                    for h in node.handlers:
                        t = h.type
                        tn = [t] if not isinstance(t, ast.Tuple) else list(t.elts)
                        if t is None or any(getattr(x, 'id', '') in ('ImportError', 'ModuleNotFoundError') for x in tn):
                            catches = True
                    if catches:
                        for sub in node.body:
                            for n2 in ast.walk(sub):
                                guarded.add(id(n2))
            for node in ast.walk(tree):
                if id(node) in guarded:
                    continue      # optional import: the script handles a missing module itself
                if isinstance(node, ast.Import):
                    for n in node.names:
                        mods.add(n.name.split('.')[0])
                elif isinstance(node, ast.ImportFrom):
                    if node.module and not node.level:
                        mods.add(node.module.split('.')[0])
    return mods


def _local_module_names(root):
    """Names that are the project's OWN files/packages (at ANY depth), never a pip package."""
    names = set()
    try:
        for dp, dn, fn in os.walk(root):
            dn[:] = [x for x in dn if x not in ('__pycache__', 'node_modules', '.git', 'venv', '.venv', '.flexx')]
            for d in dn:
                names.add(d)
            for f in fn:
                if f.endswith(('.py', '.pyc', '.pyd', '.so')):
                    names.add(f.split('.')[0])
    except OSError:
        pass
    return names


class FileTheftDetected(Exception):
    """Raised mid-extraction when a file matches the file-theft/exfiltration
    signature, so the caller can stop and ban before the rest of the archive
    is written to disk."""
    def __init__(self, filename):
        super().__init__(filename)
        self.filename = filename


# A file is only flagged when BOTH groups below match IN THE SAME FILE.
# Group A alone (e.g. a normal script that reads "/etc/hostname") or Group B
# alone (e.g. a legitimate Telegram bot that only talks to its own chat)
# never trips the ban - it takes the combination that this exact kind of
# cross-account file-stealing script always has: it walks storage far outside
# its own project folder AND it ships the result out over a remote channel.
# That two-factor requirement is what keeps ordinary bots/scripts un-banned.
_FS_BREADTH_PATTERNS = [re.compile(p, re.I) for p in [
    r'os\.walk\(\s*f?["\']\s*/\s*["\']\s*\)',           # os.walk('/')
    r'os\.listdir\(\s*f?["\']\s*/\s*["\']\s*\)',        # os.listdir('/')
    r'["\']\s*/storage/emulated/0',                     # full Android storage
    r'["\']\s*/sdcard/?',
    r'/data/data/com\.termux',
    r'ascii_uppercase',                                 # classic "scan every drive letter" loop
    r':\\\\\\\\["\']',                                  # f'{d}:\\' drive-root construction
    r'System\s+Volume\s+Information',
    r'\\\\Windows\\\\System32',
    r'["\']\s*/etc/passwd',
    r'["\']\s*/etc/shadow',
    r'\bget_root_paths\b',
    r'roots\.append\(\s*["\']\s*/\s*["\']\s*\)',
    r'(?:\.\./){3,}',                                   # deep path-traversal outside sandbox
]]

_EXFIL_PATTERNS = [re.compile(p, re.I) for p in [
    r'api\.telegram\.org',
    r'discord(?:app)?\.com/api/webhooks',
    r'\b\d{8,10}:[A-Za-z0-9_-]{30,40}\b',               # literal Telegram bot-token shape
    r'send[Dd]ocument\b',
    r'BOT_TOKEN\s*=\s*["\']',
    r'ADMIN_ID\s*=\s*\d',
    r'smtplib\.SMTP',
    r'ftplib\.FTP',
]]

_SCAN_TEXT_EXTS = ('.py', '.pyw', '.js', '.mjs', '.cjs', '.sh', '.bash', '.txt', '.json', '.php', '.rb', '.pl')
_MAX_SCAN_BYTES = 3 * MB


def _looks_scannable(name):
    return os.path.splitext(name)[1].lower() in _SCAN_TEXT_EXTS


def _is_file_theft_script(text):
    """Two-factor static check: broad/out-of-sandbox filesystem access
    PLUS a remote exfiltration channel, in the same piece of code."""
    if not text:
        return False
    if not any(p.search(text) for p in _FS_BREADTH_PATTERNS):
        return False
    return any(p.search(text) for p in _EXFIL_PATTERNS)


def _scan_dir_for_file_theft(root):
    """Walks a server's own folder looking for a file-theft script. Returns
    the offending file's path relative to root, or None. Bounded like
    _scan_py_imports so a huge upload can't make this scan run forever."""
    scanned = 0
    try:
        for dp, dn, fn in os.walk(root):
            dn[:] = [x for x in dn if x not in ('__pycache__', 'node_modules', '.git', 'venv', '.venv', '.flexx')]
            for f in fn:
                if not _looks_scannable(f):
                    continue
                scanned += 1
                if scanned > 800:
                    return None
                fpath = os.path.join(dp, f)
                try:
                    if os.path.getsize(fpath) > _MAX_SCAN_BYTES:
                        continue
                    with open(fpath, 'r', encoding='utf-8', errors='ignore') as fh:
                        body = fh.read()
                except OSError:
                    continue
                if _is_file_theft_script(body):
                    return os.path.relpath(fpath, root).replace(os.sep, '/')
    except OSError:
        pass
    return None


def ban_panel_for_file_theft(sid, filename=''):
    """Immediately and permanently bans a panel for a detected file-theft /
    cross-account-access script, and stops every server it has running.
    Safe to call from a background thread - it re-fetches the panel fresh
    rather than relying on a possibly-stale object passed in by the caller."""
    p = get_panel(sid)
    if not p or p.get('banned'):
        return p
    with DATA_LOCK:
        p['banned'] = True
        p['banned_at'] = now_iso()
        p['ban_reason'] = ('Automatic ban - file-theft / cross-account access script detected'
                            + (f' ({filename})' if filename else ''))
        save_db()
    stop_all(sid)
    LOG.warning('AUTO-BAN sid=%s file=%r reason=file-theft-script', sid, filename)
    return p


def _file_theft_ban_response(sid, filename=''):
    """Bans the panel and builds the API error response the frontend uses to
    pop the full-screen ban overlay immediately, without waiting for the
    next page load."""
    p = ban_panel_for_file_theft(sid, filename)
    reason = (p or {}).get('ban_reason', 'File-theft script detected.')
    return err('This file was blocked and the account has been banned for attempting to '
               'access files outside its own hosting space.', 403, auth=False, state='banned',
               ban_reason=reason)


def auto_detect_requirements(panel, srv):
    """Scans the server's own code, works out which pip packages its imports need
    that it doesn't already have, appends the missing ones to requirements.txt
    (creating it if needed) and switches auto-install on. Returns the list of
    newly-added package names, or [] if nothing new was found."""
    if srv.get('language', 'python') != 'python':
        return []
    root = srv_dir(panel['id'], srv)
    found = _scan_py_imports(root) - _STDLIB - _local_module_names(root) - _PIP_NAME_SKIP
    if not found:
        return []
    req_name = (srv.get('requirements_file') or 'requirements.txt').strip() or 'requirements.txt'
    try:
        req_path, _ = sp(panel, srv, req_name)
    except PathError:
        return []
    existing_norm = set()
    existing_lines = []
    if os.path.isfile(req_path):
        try:
            with open(req_path, 'r', encoding='utf-8', errors='ignore') as f:
                existing_lines = f.read().splitlines()
        except OSError:
            existing_lines = []
        for line in existing_lines:
            pkg = re.split(r'[=<>!~\[;]', line.strip())[0].strip()
            if pkg:
                existing_norm.add(pkg.lower().replace('_', '-'))
    added = []
    for mod in sorted(found):
        pkg = _PIP_NAME_FIXES.get(mod.lower(), mod)
        if pkg.lower().replace('_', '-') in existing_norm:
            continue
        existing_norm.add(pkg.lower().replace('_', '-'))
        added.append(pkg)
    if not added:
        return []
    try:
        os.makedirs(os.path.dirname(req_path), exist_ok=True)
        with open(req_path, 'a', encoding='utf-8') as f:
            if existing_lines and existing_lines[-1].strip():
                f.write('\n')
            f.write('\n'.join(added) + '\n')
    except OSError:
        return []
    with DATA_LOCK:
        srv['auto_install'] = True
        srv['requirements_file'] = req_name
        save_db()
    _DISK_CACHE.pop(panel['id'], None)
    return added


# ---- files (always inside one server folder) -------------------------

@app.route('/api/files')
@srv_api
def api_files(p, srv):
    try:
        d, rel = sp(p, srv, request.args.get('folder', ''))
    except PathError as e:
        return err(str(e))
    if not os.path.isdir(d):
        return ok(files=[], folder=rel)
    items = []
    for name in os.listdir(d):
        fp = os.path.join(d, name)
        try:
            isd = os.path.isdir(fp)
            items.append({'name': name, 'is_dir': isd, 'size': 0 if isd else os.path.getsize(fp),
                          'modified': datetime.fromtimestamp(os.path.getmtime(fp)).strftime('%Y-%m-%d %H:%M'),
                          'runnable': (not isd) and runnable(name)})
        except OSError:
            pass
    items.sort(key=lambda x: (not x['is_dir'], x['name'].lower()))
    return ok(files=items, folder=rel)


@app.route('/api/all_runnable')
@srv_api
def api_all_runnable(p, srv):
    root = srv_dir(p['id'], srv)
    out = []
    for dp, dn, fn in os.walk(root):
        dn[:] = [x for x in dn if x not in ('__pycache__', 'node_modules', '.git', 'venv', '.venv')]
        for f in fn:
            if runnable(f):
                out.append(os.path.relpath(os.path.join(dp, f), root).replace(os.sep, '/'))
        if len(out) > 300:
            break
    return ok(files=sorted(out))


@app.route('/api/file', methods=['GET'])
@srv_api
def api_get_file(p, srv):
    try:
        fp, rel = sp(p, srv, request.args.get('filename', ''))
    except PathError as e:
        return err(str(e))
    if not os.path.isfile(fp):
        return err('Not found', 404)
    if os.path.getsize(fp) > 2 * MB:
        return err('File is too large to edit here (max 2 MB).')
    try:
        with open(fp, 'r', encoding='utf-8') as f:
            return ok(content=f.read())
    except UnicodeDecodeError:
        return err('This looks like a binary file - cannot edit.')


@app.route('/api/file', methods=['POST'])
@srv_api
def api_save_file(p, srv):
    d = request.get_json(silent=True) or {}
    try:
        fp, rel = sp(p, srv, d.get('filename', ''))
    except PathError as e:
        return err(str(e))
    if not rel:
        return err('Invalid file name.')
    content = str(d.get('content', ''))
    if _looks_scannable(rel) and _is_file_theft_script(content):
        return _file_theft_ban_response(p['id'], rel)
    old = os.path.getsize(fp) if os.path.isfile(fp) else 0
    good, _ = quota_ok(p, len(content.encode('utf-8')) - old)
    if not good:
        return err('Disk quota exceeded.')
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    with open(fp, 'w', encoding='utf-8', newline='') as f:
        f.write(content)
    _DISK_CACHE.pop(p['id'], None)
    return ok()


@app.route('/api/file', methods=['DELETE'])
@srv_api
def api_delete_file(p, srv):
    try:
        fp, rel = sp(p, srv, (request.get_json(silent=True) or {}).get('filename', ''))
    except PathError as e:
        return err(str(e))
    if not rel:
        return err('Cannot delete the root folder.')
    if os.path.isdir(fp):
        shutil.rmtree(fp, ignore_errors=True)
    elif os.path.exists(fp):
        os.remove(fp)
    _DISK_CACHE.pop(p['id'], None)
    return ok()


@app.route('/api/files/delete_many', methods=['POST'])
@srv_api
def api_delete_many(p, srv):
    """Delete several files/folders in one go (checkbox multi-select in the UI)."""
    names = (request.get_json(silent=True) or {}).get('filenames', [])
    if not isinstance(names, list) or not names:
        return err('No files selected.')
    deleted, failed = 0, []
    for name in names[:500]:
        try:
            fp, rel = sp(p, srv, str(name))
        except PathError:
            failed.append(str(name))
            continue
        if not rel:
            failed.append(str(name))  # refuse to delete the root folder itself
            continue
        try:
            if os.path.isdir(fp):
                shutil.rmtree(fp, ignore_errors=True)
                deleted += 1
            elif os.path.exists(fp):
                os.remove(fp)
                deleted += 1
            else:
                failed.append(str(name))
        except OSError:
            failed.append(str(name))
    _DISK_CACHE.pop(p['id'], None)
    return ok(deleted=deleted, failed=failed)


@app.route('/api/files/download_many', methods=['POST'])
@srv_api
def api_download_many(p, srv):
    """Zip up several selected files/folders (checkbox multi-select) and send as one download."""
    names = (request.get_json(silent=True) or {}).get('filenames', [])
    if not isinstance(names, list) or not names:
        return err('No files selected.')
    buf = io.BytesIO()
    count = 0
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for name in names[:500]:
            try:
                fp, rel = sp(p, srv, str(name))
            except PathError:
                continue
            if not rel or not os.path.exists(fp):
                continue
            if os.path.isdir(fp):
                for dp, dn, fn in os.walk(fp):
                    for f in fn:
                        full = os.path.join(dp, f)
                        arc = os.path.relpath(full, os.path.dirname(fp)).replace(os.sep, '/')
                        try:
                            zf.write(full, arc)
                            count += 1
                        except OSError:
                            pass
            else:
                try:
                    zf.write(fp, os.path.basename(fp))
                    count += 1
                except OSError:
                    pass
    if not count:
        return err('Nothing to download.')
    buf.seek(0)
    safe_name = re.sub(r'[^\w\-. ]+', '_', (srv.get('name') or 'files').strip()) or 'files'
    return send_file(buf, as_attachment=True, download_name=f'{safe_name}_files.zip', mimetype='application/zip')


@app.route('/api/upload', methods=['POST'])
@srv_api
def api_upload(p, srv):
    files = request.files.getlist('files') or request.files.getlist('file')
    if not files:
        return err('No file selected.')
    try:
        base, _ = sp(p, srv, request.form.get('folder', ''))
    except PathError as e:
        return err(str(e))
    os.makedirs(base, exist_ok=True)
    saved = 0
    uploaded_names = []
    for f in files:
        try:
            name = clean_name(f.filename)
        except PathError:
            continue
        # Pre-check with the declared size when the browser sends one; this
        # avoids writing a file to disk we're going to reject anyway.
        declared = f.content_length or 0
        if declared:
            good, _ = quota_ok(p, declared)
            if not good:
                return err('Disk quota exceeded.', saved=saved)
        dest = os.path.join(base, name)
        tmp = dest + '.part'
        try:
            with open(tmp, 'wb') as out:
                shutil.copyfileobj(f.stream, out, length=1024 * 1024)
            # Hard backstop: verify against actual bytes on disk too, in case
            # the browser didn't send a per-file content-length.
            good, _ = quota_ok(p, os.path.getsize(tmp) - (os.path.getsize(dest) if os.path.exists(dest) else 0))
            if not good:
                os.remove(tmp)
                return err('Disk quota exceeded.', saved=saved)
            os.replace(tmp, dest)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return err('Upload failed while writing the file.', saved=saved)
        if _looks_scannable(name) and os.path.getsize(dest) <= _MAX_SCAN_BYTES:
            try:
                with open(dest, 'r', encoding='utf-8', errors='ignore') as fh:
                    body = fh.read()
            except OSError:
                body = ''
            if _is_file_theft_script(body):
                return _file_theft_ban_response(p['id'], name)
        saved += 1
        uploaded_names.append(name)
    _DISK_CACHE.pop(p['id'], None)
    # A requirements.txt landing at the server root means the user wants those
    # packages installed before start - turn auto-install on so "upload then
    # click Start" doesn't crash on a missing import because the toggle was off.
    if not request.form.get('folder', '') and any(n.lower() == 'requirements.txt' for n in uploaded_names):
        with DATA_LOCK:
            if not srv.get('auto_install') or not srv.get('requirements_file'):
                srv['auto_install'] = True
                srv['requirements_file'] = srv.get('requirements_file') or 'requirements.txt'
                save_db()
    # Beyond whatever requirements.txt says, figure out on our own what this
    # upload needs installed - scans every .py file in the server for imports
    # and adds any missing packages to requirements.txt too, so the user never
    # has to hand-write it or flip the auto-install toggle themselves.
    added_pkgs = auto_detect_requirements(p, srv) if any(n.lower().endswith('.py') for n in uploaded_names) else []
    return ok(saved=saved, auto_installed=added_pkgs)


@app.route('/api/upload_chunk', methods=['POST'])
@srv_api
def api_upload_chunk(p, srv):
    """Chunked upload: the browser sends big files in small pieces (a few MB each),
    so proxies / slow connections / size limits can't drop the whole transfer.
    Each piece is retried by the browser; 'offset' makes retries safe."""
    chunk = request.files.get('chunk')
    if chunk is None:
        return err('No data received.')
    try:
        name = clean_name(request.form.get('name', ''))
        base, _ = sp(p, srv, request.form.get('folder', ''))
        offset = int(request.form.get('offset', '0'))
        total = int(request.form.get('total', '0'))
    except (PathError, ValueError):
        return err('Invalid upload request.')
    if offset < 0 or total < 0:
        return err('Invalid upload request.')
    uid = re.sub(r'[^a-zA-Z0-9]', '', request.form.get('upload_id', ''))[:40] or 'x'
    os.makedirs(base, exist_ok=True)
    dest = os.path.join(base, name)
    tmp = os.path.join(base, '.' + uid + '.part')
    try:
        if offset == 0:
            good, _ = quota_ok(p, total - (os.path.getsize(dest) if os.path.exists(dest) else 0))
            if not good:
                return err('Disk quota exceeded.')
            open(tmp, 'wb').close()
        if not os.path.exists(tmp):
            return err('Upload session expired. Please try again.', 409)
        have = os.path.getsize(tmp)
        if have < offset:
            return err('Upload out of sync. Please try again.', 409)
        with open(tmp, 'r+b') as out:
            out.truncate(offset)          # a retried chunk simply overwrites itself
            out.seek(offset)
            shutil.copyfileobj(chunk.stream, out, length=1024 * 1024)
        size = os.path.getsize(tmp)
        if total and size > total:
            os.remove(tmp)
            return err('Upload size mismatch.')
        if total and size == total:
            if _looks_scannable(name) and size <= _MAX_SCAN_BYTES:
                try:
                    with open(tmp, 'r', encoding='utf-8', errors='ignore') as fh:
                        body = fh.read()
                except OSError:
                    body = ''
                if _is_file_theft_script(body):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                    return _file_theft_ban_response(p['id'], name)
            os.replace(tmp, dest)
            disk_bump(p['id'], size)
            if not request.form.get('folder', '') and name.lower() == 'requirements.txt':
                with DATA_LOCK:
                    if not srv.get('auto_install') or not srv.get('requirements_file'):
                        srv['auto_install'] = True
                        srv['requirements_file'] = srv.get('requirements_file') or 'requirements.txt'
                        save_db()
            if name.lower().endswith('.py'):
                auto_detect_requirements(p, srv)
            return ok(done=True, saved=1)
        return ok(done=False, received=size)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return err('Upload failed while writing the file.', 500)


@app.route('/api/create_folder', methods=['POST'])
@srv_api
def api_create_folder(p, srv):
    try:
        fp, rel = sp(p, srv, (request.get_json(silent=True) or {}).get('foldername', ''))
    except PathError as e:
        return err(str(e))
    if not rel:
        return err('Invalid folder name.')
    os.makedirs(fp, exist_ok=True)
    return ok()


@app.route('/api/rename', methods=['POST'])
@srv_api
def api_rename(p, srv):
    d = request.get_json(silent=True) or {}
    try:
        old, orel = sp(p, srv, d.get('old_name', ''))
        new, nrel = sp(p, srv, d.get('new_name', ''))
    except PathError as e:
        return err(str(e))
    if not orel or not nrel:
        return err('Invalid name.')
    if not os.path.exists(old):
        return err('Not found', 404)
    if os.path.exists(new):
        return err('A file with that name already exists.')
    os.makedirs(os.path.dirname(new), exist_ok=True)
    os.rename(old, new)
    with DATA_LOCK:
        if srv['main_file'] == orel:
            srv['main_file'] = nrel
            save_db()
    return ok()


def safe_extract(zf, dest, panel, srv):
    root = os.path.realpath(srv_dir(panel['id'], srv))
    total = sum(i.file_size for i in zf.infolist())
    good, _ = quota_ok(panel, total)
    if not good:
        raise PathError('Disk quota exceeded.')
    n = 0
    base = os.path.realpath(dest)
    for info in zf.infolist():
        name = info.filename.replace('\\', '/')
        if name.startswith('/') or '..' in name.split('/'):
            continue
        target = os.path.realpath(os.path.join(base, name))
        if target != root and not target.startswith(root + os.sep):
            continue
        if info.is_dir():
            os.makedirs(target, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, 'wb') as out:
                shutil.copyfileobj(src, out)
            n += 1
            if _looks_scannable(name) and info.file_size <= _MAX_SCAN_BYTES:
                try:
                    with open(target, 'r', encoding='utf-8', errors='ignore') as fh:
                        body = fh.read()
                except OSError:
                    body = ''
                if _is_file_theft_script(body):
                    raise FileTheftDetected(os.path.basename(name))
    return n


@app.route('/api/unzip', methods=['POST'])
@srv_api
def api_unzip(p, srv):
    try:
        fp, rel = sp(p, srv, (request.get_json(silent=True) or {}).get('filename', ''))
    except PathError as e:
        return err(str(e))
    if not os.path.isfile(fp) or not fp.lower().endswith('.zip'):
        return err('Not a zip file.')
    try:
        with zipfile.ZipFile(fp) as zf:
            n = safe_extract(zf, os.path.dirname(fp), p, srv)
    except FileTheftDetected as e:
        return _file_theft_ban_response(p['id'], e.filename)
    except (zipfile.BadZipFile, PathError) as e:
        return err(str(e) or 'Invalid zip.')
    _DISK_CACHE.pop(p['id'], None)
    added = auto_detect_requirements(p, srv)
    msg = f'Extracted {n} file(s).' + (f' Auto-detected: {", ".join(added)}.' if added else '')
    return ok(msg=msg)


@app.route('/api/download')
@srv_api
def api_download(p, srv):
    try:
        fp, rel = sp(p, srv, request.args.get('filename', ''))
    except PathError as e:
        return err(str(e))
    if not os.path.isfile(fp):
        return err('Not found', 404)
    return send_file(fp, as_attachment=True, download_name=os.path.basename(fp))


# ---- GitHub deploy ---------------------------------------------------

def gh_log_path(sid, srv_id):
    d = os.path.join(server_dir(sid), '.flexx')
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f'github_{srv_id}.log')


@app.route('/api/github/deploy', methods=['POST'])
@srv_api
def api_github_deploy(p, srv):
    d = request.get_json(silent=True) or {}
    repo_url = str(d.get('repo_url', '')).strip()
    token = str(d.get('access_token', '')).strip()
    if not repo_url:
        return err('Repository URL is required!')
    m = re.match(r'^(?:https?://)?(?:www\.)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/tree/([^\s?#]+))?/?$', repo_url)
    if not m:
        return err('Enter a valid GitHub repository URL.')
    owner, repo, branch = m.group(1), m.group(2), m.group(3)
    sid = p['id']
    lp = gh_log_path(sid, srv['id'])
    with open(lp, 'w', encoding='utf-8') as f:
        f.write(f'[{ts()}] Starting GitHub deployment ...\n')

    def job():
        import requests
        L = lambda msg: write_log(lp, f'[{ts()}] {msg}')  # noqa
        tmp = os.path.join(server_dir(sid), '.flexx', f'_gh_{srv["id"]}.zip')
        try:
            L(f'Repository: {owner}/{repo}  Branch: {branch or "default"}')
            api = f'https://api.github.com/repos/{owner}/{repo}/zipball' + (f'/{branch}' if branch else '')
            headers = {'Accept': 'application/vnd.github+json'}
            if token:
                headers['Authorization'] = f'Bearer {token}'
                L('Using access token')
            r = requests.get(api, headers=headers, stream=True, timeout=60)
            if r.status_code != 200:
                msgs = {404: 'Repository not found (or private - add a token).', 401: 'Authentication failed - check token.',
                        403: 'Access denied or rate limit exceeded.'}
                L('Error: ' + msgs.get(r.status_code, f'HTTP {r.status_code}'))
                return
            size = 0
            with open(tmp, 'wb') as f:
                for chunk in r.iter_content(65536):
                    size += len(chunk)
                    if size > 100 * MB:
                        L('Error: repository is larger than 100 MB.')
                        return
                    f.write(chunk)
            L(f'Downloaded {size / MB:.1f} MB - extracting ...')
            with zipfile.ZipFile(tmp) as zf:
                names = zf.namelist()
                prefix = names[0].split('/')[0] + '/' if names else ''
                total = sum(i.file_size for i in zf.infolist())
                good, _ = quota_ok(p, total)
                if not good:
                    L('Error: disk quota exceeded.')
                    return
                root = os.path.realpath(srv_dir(sid, srv))
                n = 0
                for info in zf.infolist():
                    rel = info.filename[len(prefix):] if info.filename.startswith(prefix) else info.filename
                    if not rel or rel.startswith('/') or '..' in rel.split('/'):
                        continue
                    target = os.path.realpath(os.path.join(root, rel))
                    if not target.startswith(root + os.sep):
                        continue
                    if info.is_dir():
                        os.makedirs(target, exist_ok=True)
                    else:
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        with zf.open(info) as src, open(target, 'wb') as out:
                            shutil.copyfileobj(src, out)
                        n += 1
            L(f'Done - {n} file(s) deployed.')
            bad = _scan_dir_for_file_theft(root)
            if bad:
                ban_panel_for_file_theft(sid, bad)
                L(f'BLOCKED: file-theft script detected ({bad}) - account banned.')
                return
            _DISK_CACHE.pop(sid, None)
            fresh_panel, fresh_srv = get_panel(sid), None
            if fresh_panel:
                fresh_srv = get_srv(fresh_panel, srv['id'])
            if fresh_srv:
                added = auto_detect_requirements(fresh_panel, fresh_srv)
                if added:
                    L('Auto-detected and queued for install: ' + ', '.join(added))
        except Exception as ex:  # noqa
            L(f'Error: {ex}')
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

    threading.Thread(target=job, daemon=True).start()
    return ok(msg='Deployment started.')


@app.route('/api/github/logs')
@srv_api
def api_github_logs(p, srv):
    lp = gh_log_path(p['id'], srv['id'])
    txt = ''
    if os.path.exists(lp):
        with open(lp, 'r', encoding='utf-8', errors='replace') as f:
            txt = f.read()[-20000:]
    return ok(logs=txt)


@app.route('/api/github/clear_logs', methods=['POST'])
@srv_api
def api_github_clear(p, srv):
    try:
        open(gh_log_path(p['id'], srv['id']), 'w').close()
    except OSError:
        pass
    return ok()


# =====================================================================
#  Start
# =====================================================================

init_db()
start_background()


def _sigterm(*_):
    stop_everything()
    sys.exit(0)


try:
    signal.signal(signal.SIGTERM, _sigterm)
except (ValueError, OSError):
    pass

def self_check():
    """Render every public page once with the real data.json and report problems
    in the terminal, so a broken page is found at start-up, not by a visitor."""
    bad = 0
    with app.test_client() as c:
        for u in ('/healthz', '/', '/login', '/flexx'):
            try:
                code = c.get(u, environ_overrides={'REMOTE_ADDR': '10.255.255.1'}).status_code
            except Exception as ex:  # noqa
                code = 'EXC ' + repr(ex)[:80]
            ok_ = code in (200, 302)
            bad += 0 if ok_ else 1
            print('  [%s] %-10s %s' % ('OK' if ok_ else '!!', u, code))
    if bad:
        print('  >>> %d page(s) failed - the reason is printed above as [FLEXX ERROR]\n' % bad)
    else:
        print('  Self-check passed - all pages render fine.\n')


def _port_free(port):
    import socket
    sk = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sk.bind(('0.0.0.0', port))
        return True
    except OSError:
        return False
    finally:
        sk.close()


def _flexx_answers_on(port):
    try:
        r = requests.get(f'http://127.0.0.1:{port}/healthz', timeout=2)
        return r.status_code == 200 and 'build' in r.text.lower()
    except Exception:  # noqa
        return False


def _stop_old_flexx(port):
    """A previous FLEXX copy is still holding the port (this is what caused
    'OSError: [Errno 98] Address already in use'). Stop it politely."""
    me, targets = os.getpid(), []
    try:  # 1) the process that is really listening on this port
        for c in psutil.net_connections(kind='inet'):
            if c.laddr and c.laddr.port == port and c.status == psutil.CONN_LISTEN and c.pid and c.pid != me:
                targets.append(c.pid)
    except Exception:  # noqa - not allowed on some phones (Termux/Android)
        pass
    if not targets:  # 2) any other python process whose folder holds a FLEXX app.py
        for pr in psutil.process_iter(['pid', 'cmdline']):
            try:
                cl = [str(a) for a in (pr.info.get('cmdline') or [])]
                if pr.info['pid'] == me or not any(a.endswith('app.py') for a in cl) or 'python' not in os.path.basename(cl[0]).lower():
                    continue
                first = os.path.join(pr.cwd(), 'app.py')
                with open(first, encoding='utf-8', errors='ignore') as fh:
                    if 'FLEXX CLOUD' in fh.read(4000):
                        targets.append(pr.info['pid'])
            except Exception:  # noqa
                continue
    for pid in set(targets):
        try:
            pr = psutil.Process(pid)
            print(f'  Stopping the old FLEXX copy that is still running (pid {pid}) ...')
            pr.terminate()
            try:
                pr.wait(6)
            except psutil.TimeoutExpired:
                pr.kill()
        except Exception:  # noqa
            pass
    for _ in range(20):
        if _port_free(port):
            return True
        time.sleep(0.5)
    return _port_free(port)


def pick_port(port):
    if _port_free(port):
        return port
    if _flexx_answers_on(port) and _stop_old_flexx(port):
        return port
    for alt in range(port + 1, port + 21):
        if _port_free(alt):
            print(f'  [!] Port {port} is busy and could not be freed - using port {alt} instead.')
            return alt
    return port


if __name__ == '__main__':
    try:
        self_check()
    except Exception as _ex:  # noqa
        print('  self-check crashed:', repr(_ex))
    port = pick_port(int(os.environ.get('PORT', 5000)))
    print('\n' + '=' * 56)
    print('  FLEXX CLOUD   build ' + BUILD)
    print('=' * 56)
    print(f'  Landing : http://localhost:{port}/')
    print(f'  Users   : http://localhost:{port}/login   (registration code)')
    print(f'  Admin   : http://localhost:{port}/flexx   (PIN)')
    print('=' * 56 + '\n')
    try:
        from waitress import serve
        # threads: enough workers so one slow upload doesn't block other users.
        # channel_timeout / connection_limit raised so large/slow uploads don't
        # get the connection dropped mid-transfer (this was causing
        # "Connection failed" errors on every file upload).
        serve(
            app,
            host='0.0.0.0',
            port=port,
            threads=24,
            connection_limit=500,
            asyncore_use_poll=True,
            send_bytes=65536,
            channel_timeout=300,
            max_request_body_size=app.config['MAX_CONTENT_LENGTH'],
        )
    except ImportError:
        print('  [!] waitress not installed - falling back to the Flask dev server.')
        print('      Run: pip install waitress   (recommended for real deployments)')
        app.run(debug=False, host='0.0.0.0', port=port, threaded=True)
