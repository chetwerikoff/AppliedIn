"""Offline synthetic CAPTCHA contract tests. No browser, network, owner data or Redis.

The Node vm shim executes the actual DETECT_JS and INJECT_JS expressions.
It cannot establish browser layout, cross-origin/CORS behavior, real canvas
pixels/event ordering or deferred network/Submit effects.
"""

from __future__ import annotations

import importlib.util
import hashlib
import io
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "captcha_solve.py"
_spec = importlib.util.spec_from_file_location("captcha_solve", _PATH)
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)

# Deliberately minimal DOM. Frames, attributes, event stubs and one isolated
# image canvas only; no live Node browser or transport APIs available in vm.
_NODE = r"""
'use strict';
const vm=require('node:vm');
let request=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const counts={callbacks:0,submits:0,fetches:0};
const imageMetrics={canvasCreated:0,draws:0};
const windows=[],all=[];
function matches(e,selector){
  return selector.split(',').some(raw=>{
    const s=raw.trim();
    if(s==='*')return true;
    if(s[0]==='.')return e.className.split(/\s+/).includes(s.slice(1));
    if(/^[a-z]+\.[\w-]+$/.test(s)){
      const [tag,cls]=s.split('.');
      return e.tagName.toLowerCase()===tag&&e.className.split(/\s+/).includes(cls);
    }
    const m=s.match(/^([\w-]+)?\[([\w-]+)(?:(\^=|\*=|=)(?:"([^"]*)"|([\w-]+)))?(?: i)?\]$/);
    if(m){
      if(m[1]&&e.tagName.toLowerCase()!==m[1])return false;
      const v=e.getAttribute(m[2]);if(v===null)return false;
      if(!m[3])return true;
      const a=s.endsWith(' i]')?v.toLowerCase():v;
      const expected=m[4]??m[5];
      const b=s.endsWith(' i]')?expected.toLowerCase():expected;
      return m[3]==='='?a===b:m[3]==='^='?a.startsWith(b):a.includes(b);
    }
    return e.tagName.toLowerCase()===s;
  });
}
class Element{
  constructor(tag,attrs,doc){
    this.tagName=tag.toUpperCase();this.attrs={...attrs};this.ownerDocument=doc;
    this.parentElement=null;this.children=[];this.nodeType=1;
    this.className=String(attrs.class||'');this.value='';this.innerHTML='';
    this.type=attrs.type||'text';this.isConnected=true;
    this.complete=attrs.complete!==false;this.naturalWidth=attrs.naturalWidth||100;
    this.naturalHeight=attrs.naturalHeight||40;
  }
  getAttribute(k){return Object.prototype.hasOwnProperty.call(this.attrs,k)?String(this.attrs[k]):null}
  setAttribute(k,v){this.attrs[k]=String(v)}
  appendChild(e){e.parentElement=this;this.children.push(e);return e}
  querySelectorAll(s){const out=[];const walk=n=>{for(const e of n.children){if(matches(e,s))out.push(e);walk(e)}};walk(this);return out}
  closest(s){for(let n=this;n;n=n.parentElement)if(matches(n,s))return n;return null}
  getBoundingClientRect(){
    const hidden=this.attrs.hidden===true;
    return {width:hidden?0:90,height:hidden?0:50,bottom:hidden?0:100,top:10};
  }
  dispatchEvent(ev){
    if(this.attrs['data-event-clear'])this.value='';
    if(this.attrs['data-event-submit'])this.ownerDocument.emit('submit');
    if(this.attrs['data-event-replace-callback']){
      const owner=this.closest('.g-recaptcha,.cf-turnstile');
      const name=owner&&owner.getAttribute('data-callback');
      if(name)this.ownerDocument.hostWindow[name]=()=>{counts.callbacks++};
    }
    return true;
  }
}
class Document{
  constructor(){
    this.documentElement=new Element('html',{},this);this.handlers={};
    all.push(this);
  }
  querySelectorAll(s){
    const out=[];
    if(matches(this.documentElement,s))out.push(this.documentElement);
    return out.concat(this.documentElement.querySelectorAll(s));
  }
  querySelector(s){return this.querySelectorAll(s)[0]||null}
  createElement(tag){
    if(tag!=='canvas')return new Element(tag,{},this);
    imageMetrics.canvasCreated++;
    return {width:0,height:0,getContext:()=>({drawImage:()=>{
      imageMetrics.draws++;
      if(request.fixture.tainted)throw Error('tainted')}}),
      toDataURL:()=>request.fixture.canvasURI||'data:image/png;base64,iVBORw0KGgo='};
  }
  addEventListener(event,fn){(this.handlers[event]||=[]).push(fn)}
  removeEventListener(event,fn){this.handlers[event]=(this.handlers[event]||[]).filter(f=>f!==fn)}
  emit(event){counts.submits++;for(const fn of this.handlers[event]||[])fn()}
}
function makeWindow(spec){
  const doc=new Document(),w={document:doc,location:{href:spec.url||'https://example.test/apply'},
    innerHeight:900,getComputedStyle:e=>({display:e.attrs.hidden?'none':'block',
      visibility:'visible',opacity:e.attrs.hidden?'0':String(e.attrs.opacity??'1')})};
  windows.push(w);doc.hostWindow=w;
  if(spec.password)doc.documentElement.appendChild(new Element('input',{type:'password'},doc));
  if(spec.enterprise)w.grecaptcha={enterprise:{}};
  const addFrame=(desc,parent)=>{
    const el=parent.appendChild(new Element('iframe',{src:desc.src||'',title:desc.title||'',
      id:desc.id||''},doc));
    if(desc.hidden)el.attrs.hidden=true;
    if(desc.opacity!==undefined)el.attrs.opacity=desc.opacity;
    if(desc.crossOrigin)el.contentWindow=null;
    else el.contentWindow=makeWindow(desc);
    return el;
  };
  for(const widget of spec.widgets||[]){
    const name=widget.kind==='recaptcha'?'g-recaptcha':
      widget.kind==='turnstile'?'cf-turnstile':'h-captcha';
    const attrs={class:name,'data-sitekey':widget.sitekey||'',
      'data-size':widget.size||'','data-action':widget.action||'',
      'data-cdata':widget.cdata||'','data-s':widget.s||''};
    if(widget.callback)attrs['data-callback']=widget.callback;
    if(widget.client)attrs['data-client-id']=widget.client;
    const base=widget.form?doc.documentElement.appendChild(new Element('form',{},doc)):doc.documentElement;
    const owner=base.appendChild(new Element('div',attrs,doc));
    if(widget.hidden)owner.attrs.hidden=true;
    if(widget.enterprise)w.grecaptcha={enterprise:{}};
    const receiver=widget.kind==='turnstile'?'cf-turnstile-response':'g-recaptcha-response';
    if(widget.receiver!==false){
      const attrs={name:receiver};
      if(widget.receiverCallback)attrs['data-callback']=widget.receiverCallback;
      if(widget.eventBehavior==='submit')attrs['data-event-submit']=true;
      if(widget.eventBehavior==='clear')attrs['data-event-clear']=true;
      if(widget.eventBehavior==='replace_callback')attrs['data-event-replace-callback']=true;
      owner.appendChild(new Element(widget.kind==='turnstile'?'input':'textarea',attrs,doc));
    }
    if(widget.staleReceiverForm){
      const stale=doc.documentElement.appendChild(new Element('form',{},doc));
      stale.appendChild(new Element('textarea',{name:receiver},doc));
    }
    if(widget.receiverCallback)w[widget.receiverCallback]=()=>{counts.callbacks++};
    if(widget.duplicateReceiver)owner.appendChild(new Element('textarea',{name:receiver},doc));
    if(widget.callback){
      w[widget.callback]=(answer)=>{
        counts.callbacks++;
        if(widget.behavior==='throw')throw Error('PRIVATE CALLBACK ERROR');
        if(widget.behavior==='clear'){
          const el=owner.querySelectorAll('input,textarea')[0];if(el)el.value='';
        }
        if(widget.behavior==='navigate')w.location.href='https://example.test/elsewhere';
        if(widget.behavior==='submit')doc.emit('submit');
        if(widget.behavior==='fetch')w.fetch('/synthetic');
        if(widget.behavior==='async')return {then:()=>{}};
        if(widget.behavior==='remove'){
          const el=owner.querySelectorAll('input,textarea')[0];
          if(el){el.isConnected=false;owner.children=owner.children.filter(child=>child!==el);}
        }
      };
    }
    if(widget.provider){
      addFrame({src:widget.provider,crossOrigin:true},owner);
    }
    for(const src of widget.providers||[])addFrame({src,crossOrigin:true},owner);
  }
  for(const frame of spec.frames||[])addFrame(frame,doc.documentElement);
  for(const provider of spec.providers||[])addFrame({src:provider.src,title:provider.title||'',
    crossOrigin:true},doc.documentElement);
  for(const item of spec.unreadable||[]){
    const e=doc.documentElement.appendChild(new Element(item.tag||'canvas',{
      class:item.class||'captcha'},doc));
    if(item.hidden)e.attrs.hidden=true;
  }
  for(const im of spec.images||[]){
    const form=im.noForm?doc.documentElement:
      doc.documentElement.appendChild(new Element('form',{},doc));
    const holder=im.wrapper?form.appendChild(new Element('div',{class:'captcha-image'},doc)):form;
    const img=holder.appendChild(new Element('img',{
      class:im.unmarked?'':'captcha',src:im.src||'',complete:im.loaded!==false,
      naturalWidth:im.naturalWidth??(im.loaded===false?0:100),
      naturalHeight:im.naturalHeight??40},doc));
    if(im.hidden)img.attrs.hidden=true;
    if(im.inputs!==0)for(let i=0;i<(im.inputs||1);i++)
      form.appendChild(new Element('input',{name:'captcha'},doc));
    if(im.hiddenDecoy)for(let i=0;i<im.hiddenDecoy;i++){
      const decoy=new Element('input',{name:'captcha'},doc);
      decoy.attrs.hidden=true;
      form.appendChild(decoy);
    }
    if(im.visibleOther)form.appendChild(new Element('input',{name:im.visibleOther},doc));
    if(im.callback)form.attrs['data-callback']=im.callback;
  }
  // Generic DOM tree: {tag, attrs, id, hidden, src (iframe), children}.
  const build=(nodes,parent)=>{
    for(const n of nodes||[]){
      let el;
      if(n.tag==='iframe'){
        el=addFrame({src:n.src||'',id:n.id,hidden:n.hidden,crossOrigin:true},parent);
      }else{
        el=parent.appendChild(new Element(n.tag,n.attrs||{},doc));
        if(n.hidden)el.attrs.hidden=true;
        if(n.id)el.attrs.id=n.id;
      }
      build(n.children,el);
    }
  };
  build(spec.tree,doc.documentElement);
  for(const name of spec.callbacks||[])w[name]=()=>{counts.callbacks++};
  // grecaptcha keeps the render() callback in a client that references the
  // anchor iframe element: ___grecaptcha_cfg.clients[i].X.Y = {el, callback}.
  if(spec.clients){
    const clients={};
    spec.clients.forEach((c,i)=>{
      const anchor=doc.querySelectorAll('iframe').find(f=>f.attrs.id===c.anchorId);
      clients[i]={X:{Y:{el:anchor,callback:c.callback}}};
    });
    w.___grecaptcha_cfg={clients};
  }
  w.fetch=(..._args)=>{counts.fetches++;return {ok:true}};
  return w;
}
const top=makeWindow(request.fixture);
const ctx=vm.createContext({window:top,document:top.document,URL,Event:class Event{
  constructor(type,options){this.type=type;this.options=options;}
},atob:s=>Buffer.from(s,'base64').toString('binary')});
function evaluate(expr){return JSON.parse(vm.runInContext(expr,ctx,{timeout:3000}))}
const detection=evaluate(request.detect);
let injection=null;
if(request.inject){
  if(request.drift==='password')windows[windows.length-1].document.documentElement.appendChild(
    new Element('input',{type:'password'},windows[windows.length-1].document));
  if(request.drift==='url')windows[windows.length-1].location.href='https://example.test/changed';
  if(request.drift==='callback'){
    const e=windows[windows.length-1].document.querySelector('.g-recaptcha');
    if(e)e.setAttribute('data-callback','changed_callback');
  }
  if(request.drift==='callback_impl'){
    // Same data-callback label, different callable object during solver polling.
    windows[windows.length-1].complete=()=>{counts.callbacks++};
  }
  if(request.drift==='added_frame'){
    const d=top.document;
    const el=d.documentElement.appendChild(new Element('iframe',{src:'https://example.test/protected/login'},d));
    el.contentWindow=makeWindow({url:'https://example.test/protected/login'});
  }
  if(request.drift==='replace_widget'){
    // Reactive re-render: same position, attributes and window callback, but a
    // new owner/receiver node pair. Only node identity can tell them apart.
    const doc=windows[windows.length-1].document;
    const owner=doc.querySelector('.g-recaptcha,.cf-turnstile,.h-captcha');
    if(owner&&owner.parentElement){
      const parent=owner.parentElement,idx=parent.children.indexOf(owner);
      const clone=new Element(owner.tagName.toLowerCase(),{...owner.attrs},doc);
      for(const child of owner.children){
        const c2=new Element(child.tagName.toLowerCase(),{...child.attrs},doc);
        c2.value=child.value;clone.appendChild(c2);
      }
      clone.parentElement=parent;parent.children[idx]=clone;
    }
  }
  const chosen=request.selected||detection.found.find(c=>c.visible)?.id||'none';
  const approved=JSON.parse(JSON.stringify(detection));
  for(const c of approved.found)if(c.kind==='image'){
    delete c.body;
    if(/^data:/i.test(c.src||''))c.src='data:image/sha256';
  }
  const expression=request.direct || request.inject+'('+JSON.stringify(approved)+','+
    JSON.stringify(chosen)+','+JSON.stringify(request.answer||'SYNTHETIC_TOKEN')+')';
  injection=evaluate(expression);
}
const values=[];
for(const d of all)for(const e of d.querySelectorAll('input,textarea'))values.push(e.value);
process.stdout.write(JSON.stringify({detection,injection,counts,values,imageMetrics}));
"""


def _node(fixture: dict, *, inject: bool = False, drift: str | None = None,
          answer: str = "SYNTHETIC_TOKEN", direct: str | None = None) -> dict:
    if not shutil.which("node"):
        pytest.skip("Node absent: actual DETECT_JS/INJECT_JS tests not executed")
    result = subprocess.run(
        ["node", "--input-type=commonjs", "-e", _NODE],
        input=json.dumps({"fixture": fixture, "detect": cs.DETECT_JS,
                          "inject": cs.INJECT_JS if inject else None,
                          "drift": drift, "answer": answer, "direct": direct}),
        text=True, capture_output=True, timeout=10, check=True,
    )
    return json.loads(result.stdout)


def _widget(**overrides):
    return {"url": "https://example.test/apply",
            "widgets": [{"kind": "recaptcha", "sitekey": "K",
                         "callback": "complete", **overrides}]}


def _nested(**widget):
    return {"url": "https://example.test/apply",
            "frames": [{"url": "https://example.test/one",
                        "frames": [_widget(**widget)]}]}


# Existing guard must remain the sole policy authority.
@pytest.mark.parametrize("url", [
    "https://www.linkedin.com/jobs/view/123",
    "https://lnkd.in/a", "https://example.test/login",
    "https://example.test/forgot-password", "file:///tmp/test.html",
])
def test_guard_refuses(url):
    with pytest.raises(cs.CaptchaError) as exc:
        cs.guard(url, False)
    assert exc.value.code == cs.EXIT_REFUSED


def test_guard_refuses_password_field():
    with pytest.raises(cs.CaptchaError) as exc:
        cs.guard("https://example.test/apply", True)
    assert exc.value.code == cs.EXIT_REFUSED


def test_guard_allows_application():
    cs.guard("https://example.test/apply", False)


def test_actual_js_two_nested_frames_enterprise_and_one_callback():
    page = _node(_nested(enterprise=True, s="S1", action="apply",
                  provider="https://www.google.com/recaptcha/enterprise/anchor?k=K&s=S1&sa=apply"),
                 inject=True)
    d, j = page["detection"], page["injection"]
    assert len(d["frames"]) == 3 and len(d["found"]) == 1
    assert cs.pick_challenge(d["found"])["receiverCount"] == 1
    assert cs.build_task(cs.pick_challenge(d["found"]), d["url"]) == {
        "type": "ReCaptchaV2EnterpriseTaskProxyLess",
        "websiteURL": "https://example.test/apply", "websiteKey": "K",
        "enterprisePayload": {"s": "S1"}, "pageAction": "apply"}
    assert j == {"__cs": 1, "result": "injected", "fields": 1, "callbacks": 1, "called": 1}
    assert page["counts"] == {"callbacks": 1, "submits": 0, "fetches": 0}
    assert page["values"].count("SYNTHETIC_TOKEN") == 1


@pytest.mark.parametrize("drift", ["password", "url", "callback", "callback_impl", "added_frame"])
def test_actual_js_prewrite_drift_has_zero_effects(drift):
    page = _node(_nested(), inject=True, drift=drift)
    assert page["injection"]["reason"] == "binding_changed"
    assert page["counts"]["callbacks"] == 0
    assert not any(v == "SYNTHETIC_TOKEN" for v in page["values"])


def test_actual_js_same_sitekey_separate_instances_not_merged():
    f = _widget()
    f["widgets"].append({"kind": "recaptcha", "sitekey": "K", "callback": "complete2"})
    page = _node(f)
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.code == cs.EXIT_UNSUPPORTED


def test_actual_js_keyless_hcaptcha_popup_hidden_anchor():
    f = {"url": "https://example.test/apply", "widgets": [
        {"kind": "hcaptcha", "sitekey": "", "hidden": True, "receiver": False}],
        "providers": [{"src": "https://newassets.hcaptcha.com/captcha/v1/challenge"}]}
    page = _node(f)
    assert any(c["kind"] == "hcaptcha" and c["visible"] for c in page["detection"]["found"])
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.reason == "unsupported_widget"


def test_actual_js_absent_invisible_and_opaque():
    page = _node({"url": "https://example.test/apply"})
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.code == cs.EXIT_NONE
    page = _node({"url": "https://example.test/apply",
                  "providers": [{"src": "https://unknown.test/challenge", "title": "captcha"}]})
    assert page["detection"]["opaque"]


def test_actual_js_turnstile_scoped_receiver():
    page = _node({"url": "https://example.test/apply", "widgets": [{
        "kind": "turnstile", "sitekey": "0xAB", "action": "apply",
        "cdata": "CD", "callback": "complete"}]}, inject=True)
    task = cs.build_task(cs.pick_challenge(page["detection"]["found"]), "https://example.test/apply")
    assert task == {"type": "AntiTurnstileTaskProxyLess", "websiteURL": "https://example.test/apply",
                    "websiteKey": "0xAB", "metadata": {"action": "apply", "cdata": "CD"}}
    assert page["injection"]["result"] == "injected"
    assert page["values"].count("SYNTHETIC_TOKEN") == 1


def test_actual_js_duplicate_receiver_refuses():
    page = _node(_widget(duplicateReceiver=True), inject=True)
    assert page["injection"]["reason"] == "binding_changed"
    assert page["counts"]["callbacks"] == 0


@pytest.mark.parametrize(("widget", "reason"), [
    ({"callback": ""}, "callback_missing"),
    ({"callback": "complete", "behavior": "throw"}, "possible_commit"),
    ({"callback": "complete", "behavior": "submit"}, "possible_commit"),
    ({"callback": "complete", "behavior": "fetch"}, "possible_commit"),
    ({"callback": "complete", "behavior": "async"}, "possible_commit"),
    ({"callback": "complete", "behavior": "navigate"}, "possible_commit"),
    ({"callback": "complete", "behavior": "remove"}, "possible_commit"),
    ({"callback": "complete", "behavior": "clear"}, "response_unverified"),
])
def test_actual_js_callback_outcomes(widget, reason):
    page = _node(_widget(**widget), inject=True)
    assert page["injection"]["reason"] == reason
    assert page["counts"]["callbacks"] <= 1
    # Any submission here is callback-origin, never script-issued.
    assert page["counts"]["submits"] == (1 if widget.get("behavior") == "submit" else 0)


def test_actual_js_two_bound_callbacks_fill_then_handoff():
    page = _node(_widget(receiverCallback="second"), inject=True)
    assert page["injection"]["reason"] == "callback_ambiguous"
    assert page["counts"]["callbacks"] == 0
    assert page["values"].count("SYNTHETIC_TOKEN") == 1


@pytest.mark.parametrize("event", ["submit", "clear"])
def test_actual_js_event_effect_refuses_callback(event):
    page = _node(_widget(eventBehavior=event), inject=True)
    assert page["injection"]["reason"] in ("possible_commit", "response_unverified")
    assert page["counts"]["callbacks"] == 0


def test_actual_js_keyless_visible_turnstile_refuses():
    page = _node({"url": "https://example.test/apply",
                  "widgets": [{"kind": "turnstile", "sitekey": ""}]})
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.reason == "unsupported_widget"


def test_enterprise_optional_metadata_is_not_fabricated():
    page = _node(_widget(enterprise=True))
    challenge = cs.pick_challenge(page["detection"]["found"])
    task = cs.build_task(challenge, page["detection"]["url"])
    assert task["type"] == "ReCaptchaV2EnterpriseTaskProxyLess"
    assert "enterprisePayload" not in task and "pageAction" not in task


def test_enterprise_conflicting_metadata_refused():
    page = _node(_widget(enterprise=True, s="A",
                 provider="https://www.google.com/recaptcha/enterprise/anchor?k=K&s=B"))
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.reason == "unsupported_widget"


# One PNG data URI is kept byte-exact. Canvas-based extraction is a re-encoding
# (the shim controls the encoded output, not the original image bytes).
_PNG = b"\x89PNG\r\n\x1a\n" + b"SYNTHETIC"
import base64
_URI = "data:image/png;base64," + base64.b64encode(_PNG).decode()


def test_actual_js_image_data_uri_callback_free_fill_handoff():
    page = _node({"url": "https://example.test/apply", "images": [{"src": _URI}]},
                 inject=True, answer="AB12")
    c = cs.pick_challenge(page["detection"]["found"])
    task = cs.build_task(c, "https://example.test/apply")
    assert task == {"type": "ImageToTextTask", "body": base64.b64encode(_PNG).decode()}
    assert base64.b64decode(task["body"]) == _PNG
    assert c["bodyHash"] == hashlib.sha256(task["body"].encode("ascii")).hexdigest()
    assert page["injection"]["reason"] == "callback_missing"
    assert "AB12" in page["values"]


def test_actual_js_image_isolated_canvas_reencode_and_refusals():
    f = {"url": "https://example.test/apply", "images": [{"src": "https://example.test/captcha.png"}],
         "canvasURI": _URI}
    page = _node(f)
    task = cs.build_task(cs.pick_challenge(page["detection"]["found"]), f["url"])
    assert task["body"] == base64.b64encode(_PNG).decode()
    for overrides in [{"tainted": True}, {"images": [{"src": _URI, "loaded": False}]},
                      {"images": [{"src": _URI, "inputs": 2}]}]:
        data = dict(f, **overrides)
        bad = _node(data)
        with pytest.raises(cs.CaptchaError) as exc:
            cs.pick_challenge(bad["detection"]["found"])
        assert exc.value.code == cs.EXIT_UNSUPPORTED


@pytest.mark.parametrize("unreadable", [
    [{"tag": "canvas", "class": "captcha"}],
    [{"tag": "div", "class": "captcha-image"}],
])
def test_actual_js_source_canvas_and_css_only_handoff(unreadable):
    page = _node({"url": "https://example.test/apply", "unreadable": unreadable})
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.reason == "image_unreadable"


def test_image_near_limit_keeps_injection_argument_compact(tmp_path, monkeypatch):
    image = _PNG + b"z" * (110 * 1024)
    fixture = {"url": "https://example.test/apply",
               "images": [{"src": "data:image/png;base64," + base64.b64encode(image).decode()}]}
    detected = _node(fixture)["detection"]
    exprs = []
    monkeypatch.setenv("CAPSOLVER_API_KEY", "SYNTHETIC_KEY")

    def fake_eval(session, tab, expression):
        if expression == cs.DETECT_JS:
            return detected
        exprs.append(expression)
        # Evaluate in its own realm: node-identity witnesses cannot cross a
        # process boundary, and run's approved snapshot comes from the first
        # realm. The injection result shape is what this test consumes.
        return _node(fixture, inject=True, answer="AB12")["injection"]

    def fake_solve(task, key):
        assert task["type"] == "ImageToTextTask"
        assert base64.b64decode(task["body"]) == image
        return "T", "AB12"

    monkeypatch.setattr(cs, "evaluate", fake_eval)
    monkeypatch.setattr(cs, "solve", fake_solve)
    code, log = cs.run("S", None, False, tmp_path)
    assert code == 4 and log["reason"] == "callback_missing"
    assert len(exprs) == 1 and len(exprs[0]) < 128000
    assert "AB12" not in json.dumps(log)


def test_image_body_oversize_rejected_before_payment():
    with pytest.raises(cs.CaptchaError) as exc:
        cs.build_task({"kind": "image", "body": base64.b64encode(_PNG + b"x"*262144).decode()}, "url")
    assert exc.value.reason == "image_unreadable"


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _opener(replies, calls):
    def open_req(req, timeout):
        calls.append((req.full_url, json.loads(req.data)))
        return _Resp(json.dumps(replies.pop(0)).encode())
    return open_req


def test_capsolver_provider_payloads_error_and_image_text():
    calls = []
    task = {"type": "ImageToTextTask", "body": base64.b64encode(_PNG).decode()}
    replies = [{"errorId": 0, "taskId": "T", "status": "ready", "solution": {"text": "AB12"}}]
    assert cs.solve(task, "KEY", opener=_opener(replies, calls)) == ("T", "AB12")
    assert calls[0][1]["task"] == task
    replies = [{"errorId": 1, "errorCode": "ERROR_1001",
                "errorDescription": "Synthetic payment failure"}]
    with pytest.raises(cs.CaptchaError) as exc:
        cs.solve({"type": "ReCaptchaV2EnterpriseTaskProxyLess"}, "KEY",
                 opener=_opener(replies, []))
    assert exc.value.code == cs.EXIT_ERROR
    assert exc.value.reason == "provider_error: code=ERROR_1001; description=Synthetic payment failure"


@pytest.mark.parametrize("polled", [False, True], ids=["create", "poll"])
@pytest.mark.parametrize("fields, expected", [
    ({"errorCode": "ERROR_TEST", "errorDescription": "Payment\nrequired"},
     "provider_error: code=ERROR_TEST; description=Payment required"),
    ({}, "provider_error"),
    ({"errorCode": {"secret": "SYNTHETIC_CLIENT_KEY"},
      "errorDescription": ["SYNTHETIC_CLIENT_KEY"]}, "provider_error"),
    ({"errorCode": 123, "errorDescription": None}, "provider_error"),
    ({"errorCode": "ERROR_TEST", "errorDescription": "token=OTHER_TEST_TOKEN"},
     "provider_error: code=ERROR_TEST"),
])
def test_explicit_provider_error_preserves_exit_and_request_count(polled, fields, expected):
    calls, sleeps = [], []
    replies = ([{"taskId": "T"}] if polled else []) + [{"errorId": 1, **fields}]
    with pytest.raises(cs.CaptchaError) as exc:
        cs.solve({"type": "ReCaptchaV2TaskProxyLess"}, "SYNTHETIC_CLIENT_KEY",
                 opener=_opener(replies, calls), sleep=sleeps.append, clock=lambda: 0)
    assert (exc.value.code, exc.value.reason) == (5, expected)
    assert [url for url, _ in calls] == [cs.API + "/createTask"] + (
        [cs.API + "/getTaskResult"] if polled else [])
    assert sleeps == ([cs.POLL_SECONDS] if polled else [])
    assert not replies


@pytest.mark.parametrize("polled", [False, True], ids=["create", "poll"])
def test_provider_error_main_logs_safe_bounded_diagnostics(tmp_path, monkeypatch, capsys, polled):
    key = "SYNTHETIC_CLIENT_KEY"
    # Put another complete key two characters before the description limit:
    # clipping before redaction would expose its first two characters.
    prefix = "Payment required [redacted] "
    padding = ("retry " * 40)[:238 - len(prefix)]
    raw_description = "Payment\n\t\u2028\ud800required " + key + " " + padding + key + " later"
    error = {"errorId": 1, "errorCode": "ERROR_1001 " + key,
             "errorDescription": raw_description}
    replies = ([{"taskId": "T"}] if polled else []) + [error]
    calls, sleeps, evals = [], [], []
    url = "https://example.test/apply"
    page = {"url": url, "frames": [{"url": url, "password": False}],
            "found": [{"kind": "recaptcha", "visible": True, "sitekey": "TEST_SITE",
                       "receiverCount": 1, "receiver": "test-receiver"}]}

    def fake_eval(session, tab, expression):
        evals.append(expression)
        assert expression == cs.DETECT_JS
        return page

    real_solve = cs.solve
    monkeypatch.setattr(cs, "evaluate", fake_eval)
    monkeypatch.setattr(cs, "local_dir", lambda: tmp_path)
    monkeypatch.setattr(cs, "load_api_key", lambda _: key)
    monkeypatch.setattr(cs, "solve", lambda task, key: real_solve(
        task, key, opener=_opener(replies, calls), sleep=sleeps.append, clock=lambda: 0))

    assert cs.main(["--session", "TEST_SESSION"]) == 5
    raw = (tmp_path / "captcha-log.jsonl").read_text()
    assert len(raw.splitlines()) == 1
    record = json.loads(raw)
    stdout = capsys.readouterr().out
    assert json.loads(stdout)["reason"] == record["reason"]
    assert (record["exit"], record["result"]) == (5, "failed")
    reason = record["reason"]
    assert reason.startswith("provider_error: code=ERROR_1001 [redacted]; description=")
    description = reason.split("description=", 1)[1]
    assert description == (prefix + padding + "[redacted] later")[:240].rstrip()
    assert len(description) == 240
    assert all(c.isprintable() for c in reason)
    assert key not in reason and key not in raw and key not in stdout
    assert "ERROR_1001" in raw
    assert evals == [cs.DETECT_JS]
    assert [url for url, _ in calls] == [cs.API + "/createTask"] + (
        [cs.API + "/getTaskResult"] if polled else [])
    assert sleeps == ([cs.POLL_SECONDS] if polled else [])
    assert not replies


def test_capsolver_poll_and_missing_solution():
    calls = []
    replies = [{"errorId": 0, "taskId": "T"},
               {"errorId": 0, "status": "processing"},
               {"errorId": 0, "status": "ready", "solution": {"gRecaptchaResponse": "TKN"}}]
    assert cs.solve({"type": "ReCaptchaV2TaskProxyLess"}, "KEY",
                    opener=_opener(replies, calls), sleep=lambda _: None) == ("T", "TKN")
    with pytest.raises(cs.CaptchaError) as exc:
        cs._token({"text": "not a token"}, "ReCaptchaV2TaskProxyLess")
    assert exc.value.reason == "solution_missing"


def test_run_success_uses_exact_expression_and_task(tmp_path, monkeypatch):
    fixture = _nested(enterprise=True, s="S1", action="apply",
                      provider="https://www.google.com/recaptcha/enterprise/anchor?k=K&s=S1&sa=apply")
    # The fake orchestration uses one VM realm for its detection/injection
    # evidence; function-reference witnesses cannot survive a new Node process.
    js_run = _node(fixture, inject=True)
    detected = js_run["detection"]
    monkeypatch.setenv("CAPSOLVER_API_KEY", "SYNTHETIC_KEY")
    calls = []

    def fake_eval(session, tab, expression):
        calls.append(expression)
        if expression == cs.DETECT_JS:
            return detected
        return js_run["injection"]

    captured = []

    def fake_solve(task, key):
        captured.append((task, key))
        return "TASK", "SYNTHETIC_TOKEN"

    monkeypatch.setattr(cs, "evaluate", fake_eval)
    monkeypatch.setattr(cs, "solve", fake_solve)
    code, log = cs.run("S", None, False, tmp_path)
    assert (code, log["result"]) == (0, "injected")
    assert len(calls) == 2 and len(captured) == 1
    assert captured[0][0]["enterprisePayload"] == {"s": "S1"}
    assert captured[0][0]["pageAction"] == "apply"
    assert captured[0][1] == "SYNTHETIC_KEY"
    assert "SYNTHETIC_TOKEN" not in json.dumps(log)


def test_run_guards_nested_frame_before_provider(tmp_path, monkeypatch):
    detected = _node(_nested())["detection"]
    detected["frames"][-1]["url"] = "https://example.test/login"
    monkeypatch.setattr(cs, "evaluate", lambda *a, **kw: detected)
    monkeypatch.setattr(cs, "solve", lambda *a, **kw: pytest.fail("paid task must not run"))
    code, log = cs.run("S", None, False, tmp_path)
    assert code == 2
    assert log["reason"] == "protected_page: login / sign-up path in frame https://example.test"


def _with_blank_child(**child):
    detected = _node(_widget())["detection"]
    detected["frames"].append({"path": "top/iframe:9::|src:", "url": "about:blank",
                               "password": False, **child})
    return detected


def test_guard_child_blank_frame_skips_host_rule_only():
    cs.guard("about:blank", False, child=True)
    cs.guard("about:srcdoc", False, child=True)
    for url in ("about:blank", "about:srcdoc"):
        with pytest.raises(cs.CaptchaError):
            cs.guard(url, False)  # top frame keeps the full rule
    with pytest.raises(cs.CaptchaError):
        cs.guard("about:blank", True, child=True)
    with pytest.raises(cs.CaptchaError):
        cs.guard("data:text/html,x", False, child=True)
    with pytest.raises(cs.CaptchaError):
        cs.guard("javascript:void(0)", False, child=True)


def test_run_top_page_with_empty_blank_child_passes_guard(tmp_path, monkeypatch):
    detected = _with_blank_child()
    monkeypatch.setattr(cs, "evaluate", lambda *a, **kw: detected)
    code, log = cs.run("S", None, True, tmp_path)
    assert (code, log.get("result")) == (0, "dry_run")


def test_run_blank_child_with_password_is_refused(tmp_path, monkeypatch):
    detected = _with_blank_child(password=True)
    monkeypatch.setattr(cs, "evaluate", lambda *a, **kw: detected)
    monkeypatch.setattr(cs, "solve", lambda *a, **kw: pytest.fail("paid task must not run"))
    code, log = cs.run("S", None, False, tmp_path)
    assert code == 2
    assert log["reason"] == "protected_page: password field in frame about"


def test_run_top_blank_url_is_refused(tmp_path, monkeypatch):
    detected = _node(_widget())["detection"]
    detected["url"] = detected["frames"][0]["url"] = "about:blank"
    monkeypatch.setattr(cs, "evaluate", lambda *a, **kw: detected)
    code, log = cs.run("S", None, True, tmp_path)
    assert (code, log["reason"]) == (2, "protected_page: not a web page in frame about")


def test_run_refusal_reason_omits_path_and_query(tmp_path, monkeypatch):
    detected = _with_blank_child(url="https://accounts.example.com/login?token=SECRET", password=True)
    monkeypatch.setattr(cs, "evaluate", lambda *a, **kw: detected)
    code, log = cs.run("S", None, False, tmp_path)
    assert code == 2
    assert "SECRET" not in log["reason"] and "/login" not in log["reason"]
    assert log["reason"].endswith("in frame https://accounts.example.com")


def test_run_fails_closed_after_ambiguous_callback(tmp_path, monkeypatch):
    monkeypatch.setenv("CAPSOLVER_API_KEY", "KEY")
    detected = _node(_widget(callback=""))["detection"]
    def eval_fake(session, tab, expr):
        if expr == cs.DETECT_JS:
            return detected
        return _node(_widget(callback=""), inject=True)["injection"]
    monkeypatch.setattr(cs, "evaluate", eval_fake)
    monkeypatch.setattr(cs, "solve", lambda *a: ("T", "VERY_PRIVATE_TOKEN"))
    code, log = cs.run("S", None, False, tmp_path)
    assert code == 4 and log["reason"] == "callback_missing"
    assert "VERY_PRIVATE_TOKEN" not in json.dumps(log)


def test_run_malformed_postmutation_result_is_possible_commit(tmp_path, monkeypatch):
    monkeypatch.setenv("CAPSOLVER_API_KEY", "KEY")
    detected = _node(_widget())["detection"]
    replies = iter([detected, {"__cs": 1, "reason": {"untrusted": "value"}}])
    monkeypatch.setattr(cs, "evaluate", lambda *args: next(replies))
    monkeypatch.setattr(cs, "solve", lambda *args: ("T", "PRIVATE_TEST_TOKEN"))
    code, log = cs.run("S", None, False, tmp_path)
    assert code == 4 and log["reason"] == "possible_commit"
    assert "PRIVATE_TEST_TOKEN" not in json.dumps(log)


def test_run_dry_run_is_not_injected(tmp_path, monkeypatch):
    detected = _node(_widget())["detection"]
    monkeypatch.setattr(cs, "evaluate", lambda *a: detected)
    monkeypatch.setattr(cs, "solve", lambda *a: pytest.fail("dry run must not solve"))
    code, log = cs.run("S", None, True, tmp_path)
    assert code == 0 and log["result"] == "dry_run"


def test_evaluate_preserves_own_session_context():
    calls = []

    def runner(argv, **kw):
        calls.append(argv)
        if argv[1:3] == ["cooperate", "sync"]:
            data = {"context_id": "C", "observation_id": "O"}
        else:
            data = {"value": json.dumps({"__cs": 1, "url": "safe"})}
        return SimpleNamespace(returncode=0, stdout=json.dumps(data), stderr="")

    assert cs.evaluate("S", "TAB", "1+1", runner=runner)["url"] == "safe"
    assert calls[1][calls[1].index("--context")+1] == "C"
    assert calls[1][calls[1].index("--observation")+1] == "O"
    assert calls[1][calls[1].index("--tab-id")+1] == "TAB"


def test_key_and_balance_utility_compat(tmp_path, monkeypatch):
    monkeypatch.delenv("CAPSOLVER_API_KEY", raising=False)
    (tmp_path / "secrets.json").write_text(json.dumps({"other": "ok"}))
    cs.save_api_key(tmp_path, "  TEST_KEY ")
    assert cs.load_api_key(tmp_path) == "TEST_KEY"
    assert json.loads((tmp_path / "secrets.json").read_text())["other"] == "ok"
    assert (tmp_path / "secrets.json").stat().st_mode & 0o777 == 0o600
    calls = []
    assert cs.balance("TEST_KEY", opener=_opener([{"errorId": 0, "balance": 12.5}], calls)) == 12.5



def test_actual_js_cross_kind_provider_nested_in_recaptcha_is_not_owned():
    fixture = _widget(providers=["https://newassets.hcaptcha.com/captcha/v1/challenge"])
    page = _node(fixture)
    kinds = [c["kind"] for c in page["detection"]["found"] if c["visible"]]
    assert sorted(kinds) == ["hcaptcha", "recaptcha"]
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert (exc.value.code, exc.value.reason) == (4, "unsupported_widget")


def test_actual_js_distinct_same_key_anchors_do_not_collapse():
    anchor = "https://www.google.com/recaptcha/api2/anchor?k=K"
    fixture = _widget(providers=[anchor, anchor])
    page = _node(fixture, inject=True)
    assert len(page["detection"]["found"]) == 1
    assert page["detection"]["found"][0]["invalid"]
    assert len(page["detection"]["found"][0]["providerFrames"]) == 2
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.reason == "unsupported_widget"
    assert page["injection"]["reason"] == "binding_changed"
    assert page["counts"]["callbacks"] == 0
    assert "SYNTHETIC_TOKEN" not in page["values"]


def test_actual_js_one_anchor_and_bframe_remain_one_instance():
    fixture = _widget(providers=[
        "https://www.google.com/recaptcha/api2/anchor?k=K",
        "https://www.google.com/recaptcha/api2/bframe?k=K",
    ])
    page = _node(fixture, inject=True)
    challenge = cs.pick_challenge(page["detection"]["found"])
    assert not challenge["invalid"]
    assert len(challenge["providerFrames"]) == 2
    assert page["injection"]["result"] == "injected"
    assert page["counts"]["callbacks"] == 1


def test_actual_js_input_event_callback_replacement_is_not_invoked():
    page = _node(_widget(eventBehavior="replace_callback"), inject=True)
    assert page["injection"]["reason"] == "possible_commit"
    assert page["counts"]["callbacks"] == 0
    assert page["values"].count("SYNTHETIC_TOKEN") == 1


def test_actual_js_unmarked_image_inside_wrapper_is_not_absent():
    fixture = {"url": "https://example.test/apply",
               "images": [{"src": _URI, "wrapper": True, "unmarked": True}]}
    page = _node(fixture, inject=True, answer="AB12")
    challenge = cs.pick_challenge(page["detection"]["found"])
    assert challenge["kind"] == "image"
    assert cs.build_task(challenge, fixture["url"]) == {
        "type": "ImageToTextTask", "body": base64.b64encode(_PNG).decode()}
    assert page["injection"]["reason"] == "callback_missing"
    assert "AB12" in page["values"]
    # A sibling with no provable local input association still hands off.
    uncertain = _node({"url": fixture["url"], "images": [
        {"src": _URI, "wrapper": True, "unmarked": True, "noForm": True}]})
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(uncertain["detection"]["found"])
    assert exc.value.reason == "image_unreadable"


@pytest.mark.parametrize(("width", "height"), [
    (12000, 12000), (5000, 10), (3000, 3000),
])
def test_actual_js_large_intrinsic_image_refused_before_canvas(width, height):
    fixture = {"url": "https://example.test/apply", "images": [{
        "src": "https://example.test/captcha.png",
        "naturalWidth": width, "naturalHeight": height,
    }]}
    page = _node(fixture)
    assert page["imageMetrics"] == {"canvasCreated": 0, "draws": 0}
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert (exc.value.code, exc.value.reason) == (4, "image_unreadable")


def test_actual_js_detached_same_key_provider_frame_is_not_coalesced():
    # A document-level provider iframe with the same key but different metadata
    # is unrelated to the visible owner; folding it in would pay for the wrong
    # challenge and call the owner's callback.
    fixture = {
        "url": "https://example.test/apply",
        "widgets": [{"kind": "recaptcha", "sitekey": "K", "callback": "complete"}],
        "providers": [{"src": "https://www.google.com/recaptcha/enterprise/anchor?k=K&s=S&sa=apply"}],
    }
    page = _node(fixture)
    visible = [c for c in page["detection"]["found"] if c["visible"]]
    assert len(visible) == 2
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert (exc.value.code, exc.value.reason) == (4, "unsupported_widget")


@pytest.mark.parametrize("invisible", [{"hidden": True}, {"opacity": 0}])
def test_actual_js_hidden_embedding_frame_is_not_selected(invisible):
    fixture = {"url": "https://example.test/apply", "frames": [{
        "url": "https://example.test/one", **invisible,
        "widgets": [{"kind": "recaptcha", "sitekey": "K", "callback": "complete"}]}]}
    page = _node(fixture, inject=True, answer="AB12")
    assert page["detection"]["found"]
    assert all(not c["visible"] for c in page["detection"]["found"])
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.code == cs.EXIT_NONE
    assert page["injection"]["reason"] == "binding_changed"
    assert page["counts"]["callbacks"] == 0
    assert "AB12" not in page["values"]


@pytest.mark.parametrize("visible_input", [True, False])
def test_actual_js_css_hidden_image_answer_decoy_not_bound(visible_input):
    fixture = {"url": "https://example.test/apply", "images": [{
        "src": _URI, "inputs": 1 if visible_input else 0,
        "hiddenDecoy": 1, "visibleOther": "answer"}]}
    page = _node(fixture, inject=True, answer="AB12")
    challenge = page["detection"]["found"][0]
    if visible_input:
        assert challenge["receiverCount"] == 1
        picked = cs.pick_challenge(page["detection"]["found"])
        assert cs.build_task(picked, fixture["url"])["type"] == "ImageToTextTask"
        assert page["injection"]["reason"] == "callback_missing"
        assert "AB12" in page["values"]
    else:
        assert challenge["receiverCount"] == 0
        with pytest.raises(cs.CaptchaError) as exc:
            cs.pick_challenge(page["detection"]["found"])
        assert exc.value.reason == "image_unreadable"
        assert page["injection"]["reason"] == "binding_changed"
        assert "AB12" not in page["values"]
    assert page["counts"]["callbacks"] == 0


def test_actual_js_same_position_replacement_is_binding_changed():
    page = _node(_widget(), inject=True, drift="replace_widget")
    assert page["injection"]["reason"] == "binding_changed"
    assert page["counts"]["callbacks"] == 0
    assert "SYNTHETIC_TOKEN" not in page["values"]


def test_actual_js_cross_form_stale_receiver_is_not_bound():
    # The owner's form has no response field; a stale field in an unrelated
    # form must not be treated as the selected widget's receiver.
    fixture = {"url": "https://example.test/apply", "widgets": [{
        "kind": "recaptcha", "sitekey": "K", "callback": "complete",
        "form": True, "receiver": False, "staleReceiverForm": True,
        "provider": "https://www.google.com/recaptcha/api2/anchor?k=K"}]}
    page = _node(fixture)
    assert len(page["detection"]["found"]) == 1
    assert page["detection"]["found"][0]["receiverCount"] == 0
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert (exc.value.code, exc.value.reason) == (4, "unsupported_widget")


# ---------------------------------------------------------------- #437
# DOM shapes taken from live pages: grecaptcha.render() puts the anchor iframe
# and the response textarea side by side under one wrapper, and appends the
# popup (bframe) iframe to <body>, outside the widget.

_ANCHOR = "https://www.google.com/recaptcha/api2/anchor?ar=1&k=K&size={size}"
_BFRAME = "https://www.google.com/recaptcha/api2/bframe?hl=en&k=K"
_URL = "https://example.test/apply"


def _rendered(*, size="normal", popup=None, callback=True, receiver=True, owner=False):
    """popup: None (no bframe), "hidden" or "open". owner: marked .g-recaptcha div."""
    inner = [{"tag": "div", "children": [{"tag": "iframe", "id": "anchor",
                                          "src": _ANCHOR.format(size=size)}]}]
    if receiver:
        inner.append({"tag": "textarea", "attrs": {"name": "g-recaptcha-response",
                                                   "id": "g-recaptcha-response"}})
    holder = {"tag": "div", "id": "render", "children": [{"tag": "div", "children": inner}]}
    if owner:
        holder["attrs"] = {"class": "g-recaptcha", "data-sitekey": "K"}
    tree = [{"tag": "form", "children": [holder]}]
    if popup:
        tree.append({"tag": "div", "children": [{"tag": "iframe", "id": "popup", "src": _BFRAME,
                                                 "hidden": popup == "hidden"}]})
    fixture = {"url": _URL, "tree": tree}
    if callback:
        fixture["callbacks"] = ["complete"]
        fixture["clients"] = [{"anchorId": "anchor", "callback": "complete"}]
    return fixture


def _visible(page):
    return [c for c in page["detection"]["found"] if c["visible"]]


def test_437_checkbox_before_submit_is_one_challenge_and_solves():
    # Synthetic DOM: anchor drawn by render(), no marked owner, popup closed.
    page = _node(_rendered(popup="hidden"), inject=True)
    assert len(page["detection"]["found"]) == 1
    challenge = cs.pick_challenge(page["detection"]["found"])
    assert (challenge["receiverCount"], challenge["callbacks"]) == (1, ["anchor:0:root.X.Y.callback"])
    assert cs.build_task(challenge, _URL) == {
        "type": "ReCaptchaV2TaskProxyLess", "websiteURL": _URL, "websiteKey": "K"}
    assert page["injection"] == {"__cs": 1, "result": "injected", "fields": 1, "callbacks": 1, "called": 1}
    assert page["counts"] == {"callbacks": 1, "submits": 0, "fetches": 0}
    assert page["values"].count("SYNTHETIC_TOKEN") == 1


def test_437_open_popup_with_anchor_is_one_challenge_after_submit():
    # Ashby after Submit: invisible widget, image grid (bframe) open on top.
    page = _node(_rendered(size="invisible", popup="open"), inject=True)
    assert len(page["detection"]["found"]) == 1
    challenge = cs.pick_challenge(page["detection"]["found"])
    assert challenge["frame"] == "bframe" and challenge["receiverCount"] == 1
    assert [f["frame"] for f in challenge["providerFrames"]] == ["anchor", "bframe"]
    assert cs.build_task(challenge, _URL)["isInvisible"] is True
    assert page["injection"]["result"] == "injected"
    assert page["counts"] == {"callbacks": 1, "submits": 0, "fetches": 0}


def test_437_invisible_widget_with_closed_popup_is_no_challenge():
    page = _node(_rendered(size="invisible", popup="hidden"))
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.code == cs.EXIT_NONE


@pytest.mark.parametrize("popup", ["hidden", "open"])
def test_437_marked_owner_with_body_level_popup_is_one_challenge(popup):
    page = _node(_rendered(owner=True, popup=popup), inject=True)
    assert len(page["detection"]["found"]) == 1
    challenge = cs.pick_challenge(page["detection"]["found"])
    assert challenge["frame"] == ("bframe" if popup == "open" else "anchor")
    assert challenge["size"] == "normal"
    task = cs.build_task(challenge, _URL)
    assert "isInvisible" not in task  # a checkbox that opens a grid is not invisible
    assert page["injection"]["result"] == "injected"


def test_437_popup_never_merges_into_two_candidate_widgets():
    f = _rendered(popup="open")
    second = _rendered()["tree"][0]
    second["children"][0]["id"] = "render2"
    second["children"][0]["children"][0]["children"][0]["id"] = "anchor2"
    f["tree"].insert(1, second)
    page = _node(f)
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert (exc.value.code, exc.value.reason) == (4, "unsupported_widget")


def test_437_popup_of_another_sitekey_is_not_merged():
    f = _rendered(popup="open")
    f["tree"][1]["children"][0]["src"] = _BFRAME.replace("k=K", "k=OTHER")
    page = _node(f)
    assert len(_visible(page)) == 2
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.check == "visible_count"


def test_437_popup_alone_has_no_receiver_and_is_refused():
    f = {"url": _URL, "tree": [{"tag": "div", "children": [{"tag": "iframe", "src": _BFRAME}]},
                               {"tag": "textarea", "attrs": {"name": "g-recaptcha-response"}}]}
    page = _node(f)
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert (exc.value.reason, exc.value.check) == ("unsupported_widget", "receiver_count")


def test_437_two_response_fields_under_one_wrapper_refused():
    f = _rendered()
    wrapper = f["tree"][0]["children"][0]["children"][0]
    wrapper["children"].append({"tag": "textarea", "attrs": {"name": "g-recaptcha-response"}})
    page = _node(f, inject=True)
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.check == "receiver_count"
    assert page["injection"]["reason"] == "binding_changed"


def test_437_render_callback_belongs_to_the_anchor_it_references():
    f = _rendered(callback=False)
    f["callbacks"] = ["other"]
    f["tree"][0]["children"][0]["children"][0]["children"][0]["children"][0]["id"] = "anchor"
    f["clients"] = [{"anchorId": "missing", "callback": "other"}]
    page = _node(f, inject=True)
    assert page["injection"]["reason"] == "callback_missing"
    assert page["counts"]["callbacks"] == 0


def test_437_hcaptcha_still_refused():
    page = _node({"url": _URL, "tree": [{"tag": "div", "attrs": {"class": "h-captcha", "data-sitekey": "H"}}]})
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.check == "hcaptcha"


def _zoho(inputs=1, container="crc-captcha-container", outside=False):
    field = lambda: {"tag": "input", "attrs": {"type": "text", "placeholder": "Type below image text"}}
    img = {"tag": "img", "attrs": {"alt": "CAPTCHA", "src": _URI, "complete": True}}
    cell = {"tag": "div", "attrs": {"class": "crc-captcha"},
            "children": [{"tag": "div", "attrs": {"class": container}, "children": [img]}]
            + [{"tag": "lyte-input", "children": [field()]} for _ in range(inputs)]}
    form_kids = [{"tag": "rec-captcha-component", "children": [cell]}]
    if outside:
        form_kids.append(field())
    return {"url": _URL, "tree": [{"tag": "form", "children": form_kids}]}


def test_437_image_text_with_unnamed_answer_field_is_solved():
    # Zoho Recruit: img alt=CAPTCHA, answer input has no name or id.
    page = _node(_zoho(), inject=True, answer="AB12")
    challenge = cs.pick_challenge(page["detection"]["found"])
    assert challenge["kind"] == "image" and challenge["receiverCount"] == 1
    assert cs.build_task(challenge, _URL)["type"] == "ImageToTextTask"
    assert "AB12" in page["values"]
    # No callback exists on this form: the answer is filled, then the agent takes over.
    assert page["injection"]["reason"] == "callback_missing"


@pytest.mark.parametrize("fixture", [_zoho(inputs=2), _zoho(inputs=0, outside=True)])
def test_437_image_text_answer_field_must_be_unambiguous_and_captcha_scoped(fixture):
    # Two candidates, or a lone text field outside every CAPTCHA-named ancestor.
    page = _node(fixture)
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert (exc.value.reason, exc.value.check) == ("image_unreadable", "image_status")


def test_437_image_text_answer_field_search_stops_at_the_form():
    # The image sits in an unnamed wrapper: the search never leaves it for the form.
    f = _zoho()
    cell = f["tree"][0]["children"][0]["children"][0]
    cell["attrs"]["class"] = "plain"
    f["tree"][0]["children"][0]["tag"] = "div"
    page = _node(f)
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    assert exc.value.reason == "image_unreadable"


def test_437_refusal_names_the_check_without_secrets():
    two = _rendered(popup="open")
    two["tree"][1]["children"][0]["src"] = _BFRAME.replace("k=K", "k=SECRETKEY")
    page = _node(two)
    with pytest.raises(cs.CaptchaError) as exc:
        cs.pick_challenge(page["detection"]["found"])
    err = exc.value
    assert (err.check, err.detail["visible_count"]) == ("visible_count", 2)
    summary = json.dumps(err.detail)
    assert "SECRETKEY" not in summary and "example.test" not in summary and "google" not in summary
    kinds = [(i["kind"], i["frame"], i["receiverCount"], i["sitekey"]) for i in err.detail["found"]]
    assert ("recaptcha", "bframe", 0, True) in kinds


def test_437_run_logs_refusal_check_and_never_the_key(tmp_path, monkeypatch):
    two = _rendered(popup="open")
    two["tree"][1]["children"][0]["src"] = _BFRAME.replace("k=K", "k=SECRETKEY")
    detected = _node(two)["detection"]
    monkeypatch.setenv("CAPSOLVER_API_KEY", "API-KEY-VALUE")
    monkeypatch.setattr(cs, "evaluate", lambda *a: detected)
    monkeypatch.setattr(cs, "solve", lambda *a: pytest.fail("no payment on a refused widget"))
    code, log = cs.run("S", None, False, tmp_path)
    assert (code, log["reason"], log["check"], log["visible_count"]) == (4, "unsupported_widget", "visible_count", 2)
    text = json.dumps(log)
    assert "SECRETKEY" not in text and "API-KEY-VALUE" not in text
    cs.write_log(tmp_path, log)
    assert json.loads((tmp_path / "captcha-log.jsonl").read_text())["check"] == "visible_count"
