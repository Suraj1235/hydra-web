"""Dependency-free HTML used by the secure loopback preview."""

from __future__ import annotations


def render_loopback_ui() -> str:
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Hydra secure handoff</title>
  <style>
    :root { color-scheme: dark; font-family: system-ui, sans-serif; }
    body { margin: 0; background: #111418; color: #f4f7fa; overflow: hidden; }
    header { height: 42px; display: flex; align-items: center; gap: 10px;
      padding: 0 12px; background: #171c22; border-bottom: 1px solid #303842; }
    #status { color: #8fd7b5; font-size: 13px; }
    canvas { display: block; width: 100vw; height: calc(100vh - 43px);
      object-fit: contain; outline: none; cursor: default; }
  </style>
</head>
<body>
  <header><strong>Hydra secure handoff</strong><span id="status">Connecting</span></header>
  <canvas id="view" tabindex="0" aria-label="Interactive browser preview"></canvas>
  <script>
  (() => {
    const status = document.getElementById('status');
    const canvas = document.getElementById('view');
    const ctx = canvas.getContext('2d');
    let sequence = 0;
    let socket;
    const wsUrl = new URL(window.location.href);
    wsUrl.protocol = wsUrl.protocol === 'https:' ? 'wss:' : 'ws:';
    wsUrl.pathname = wsUrl.pathname.replace('/preview/', '/ws/').replace('/handoff/', '/ws/');

    function send(event) {
      if (socket?.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({type: 'input', event: {...event, sequence: ++sequence}}));
      }
    }
    function requestFrame() {
      if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({type: 'frame_request'}));
    }
    function connect() {
      socket = new WebSocket(wsUrl);
      socket.onopen = () => { status.textContent = 'Connected'; requestFrame(); };
      socket.onclose = () => { status.textContent = 'Handoff closed'; };
      socket.onerror = () => { status.textContent = 'Connection failed'; };
      socket.onmessage = async ({data}) => {
        const message = JSON.parse(data);
        if (message.type === 'frame') {
          const image = new Image();
          image.onload = () => {
            canvas.width = image.naturalWidth; canvas.height = image.naturalHeight;
            ctx.drawImage(image, 0, 0); window.setTimeout(requestFrame, 350);
          };
          image.src = `data:${message.media_type};base64,${message.data}`;
        }
      };
    }
    canvas.addEventListener('pointerdown', event => {
      canvas.focus();
      const box = canvas.getBoundingClientRect();
      send({kind: 'pointer', x: (event.clientX-box.left)*canvas.width/box.width,
        y: (event.clientY-box.top)*canvas.height/box.height, button: event.button});
    });
    canvas.addEventListener('wheel', event => {
      event.preventDefault(); send({kind: 'scroll', delta_x: event.deltaX, delta_y: event.deltaY});
    }, {passive: false});
    canvas.addEventListener('keydown', event => {
      event.preventDefault(); send({kind: 'keyboard', key: event.key,
        text: event.key.length === 1 ? event.key : null});
    });
    connect();
  })();
  </script>
</body>
</html>"""


def render_mcp_app_ui() -> str:
    """Render an MCP Apps bridge component without embedding destination HTML."""
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Hydra live preview</title><style>
:root{color-scheme:dark;font-family:system-ui,sans-serif}body{margin:0;background:#111418;color:#f4f7fa}
header{height:40px;display:flex;align-items:center;gap:10px;padding:0 12px;background:#171c22;border-bottom:1px solid #303842}
#status{font-size:13px;color:#8fd7b5}canvas{display:block;width:100vw;height:calc(100vh - 41px);outline:none;object-fit:contain}
</style></head><body><header><strong>Hydra live preview</strong><span id="status">Waiting for handoff</span></header>
<canvas id="view" tabindex="0" aria-label="Interactive browser preview"></canvas><script>
(()=>{const status=document.getElementById('status'),canvas=document.getElementById('view'),ctx=canvas.getContext('2d');
let socket,sequence=0;function connect(url){if(!url||socket)return;socket=new WebSocket(url);socket.onopen=()=>{status.textContent='Connected';frame()};
socket.onclose=()=>status.textContent='Handoff closed';socket.onerror=()=>status.textContent='Connection failed';socket.onmessage=({data})=>{const m=JSON.parse(data);
if(m.type==='frame'){const image=new Image();image.onload=()=>{canvas.width=image.naturalWidth;canvas.height=image.naturalHeight;ctx.drawImage(image,0,0);setTimeout(frame,350)};
image.src=`data:${m.media_type};base64,${m.data}`}}}function frame(){if(socket?.readyState===WebSocket.OPEN)socket.send(JSON.stringify({type:'frame_request'}))}
function send(event){if(socket?.readyState===WebSocket.OPEN)socket.send(JSON.stringify({type:'input',event:{...event,sequence:++sequence}}))}
window.addEventListener('message',event=>{if(event.source!==window.parent)return;const m=event.data;if(!m||m.jsonrpc!=='2.0')return;
if(m.method==='ui/notifications/tool-result'){connect(m.params?._meta?.['hydra/previewUrl'])}});
window.parent.postMessage({jsonrpc:'2.0',id:1,method:'ui/initialize',params:{protocolVersion:'2025-06-18'}},'*');
canvas.addEventListener('pointerdown',event=>{canvas.focus();const b=canvas.getBoundingClientRect();send({kind:'pointer',x:(event.clientX-b.left)*canvas.width/b.width,y:(event.clientY-b.top)*canvas.height/b.height,button:event.button})});
canvas.addEventListener('wheel',event=>{event.preventDefault();send({kind:'scroll',delta_x:event.deltaX,delta_y:event.deltaY})},{passive:false});
canvas.addEventListener('keydown',event=>{event.preventDefault();send({kind:'keyboard',key:event.key,text:event.key.length===1?event.key:null})});})();
</script></body></html>"""
