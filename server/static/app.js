'use strict';
/* PS5 Remote — browser client.
 * Video/audio, main path: WebRTC (RTP over UDP) → <video>/<audio>; H.264 + Opus straight from the PS5, the
 *   browser resends lost packets (NACK) and asks for a keyframe (PLI) itself. See the "WebRTC" section.
 * Fallback (UDP blocked, no H.264 decoder, setting "WebSocket"): raw H.264 (Annex-B) over the WebSocket →
 *   WebCodecs VideoDecoder → canvas; raw Opus → AudioDecoder → Web Audio with an adaptive jitter buffer.
 * Input: keyboard (remappable), mouse (pointer lock), Gamepad API, touch pad — always over the WebSocket.
 * Latency (WebSocket path): the page acks received video timestamps; the server stops sending when we fall behind.
 */
const $ = (id) => document.getElementById(id);
const MSG_VIDEO = 1, MSG_AUDIO = 2;

const store = {
  get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} },
};

// ------------------------------------------------------------------ connection
let ws = null, wsOpen = false, lastStatus = {}, rtt = 0, lagMs = 0, kicked = false, idleOut = false;
let me = { role: 'user', approved: true, can_control: false, requested: false };
function wsUrl() { const u = new URL('ws/view', location.href); u.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'; return u.href; }
function send(obj) { if (wsOpen) ws.send(JSON.stringify(obj)); }

function connect() {
  ws = new WebSocket(wsUrl());
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => {
    wsOpen = true; lastVideoTs = null;
    const tryRtc = wantRtc();
    send({ type: 'hello', acks: true, rtc: tryRtc }); // rtc: true → the server sends no media over the socket
    if (tryRtc) startRtc();
    if (!gotFrame) setOverlay('Ждём картинку с консоли…');
  };
  ws.onclose = () => {
    wsOpen = false; resetVideo(); gotFrame = false;
    stopRtc(); if (via === 'rtc') { via = 'ws'; showScreen(canvas); }
    if (kicked) { setTimeout(() => location.reload(), 4000); return; }
    if (idleOut) return;
    setOverlay(navigator.onLine ? 'Связь с сервером потеряна. Переподключение…' : 'Нет интернета. Переподключение…');
    setStatus({ state: 'offline', detail: 'нет связи с сервером' });
    setTimeout(() => fetch('api/status').then((r) => { if (r.status === 401) { allowLeave = true; location.reload(); } }).catch(() => {}).finally(connect), 2000);
  };
  ws.onmessage = (ev) => {
    if (typeof ev.data === 'string') {
      const m = JSON.parse(ev.data);
      if (m.type === 'pong') { if (m.t) rtt = performance.now() - m.t; lagMs = m.lag || 0; rtcInfo = m.rtc || null; renderVia(); }
      if (m.type === 'status' || m.type === 'pong') setStatus(m);
      if (m.type === 'congestion') onCongestion(m);
      if (m.type === 'you') onYou(m);
      if (m.type === 'admin_state') renderAdmin(m);
      if (m.type === 'log') addLog(m.event);
      if (m.type === 'afk') onAfk(m);
      if (m.type === 'rtc_answer' && pc) pc.setRemoteDescription({ type: 'answer', sdp: m.sdp }).catch((e) => rtcFailed('ответ сервера: ' + e, true));
      if (m.type === 'rtc_error') rtcFailed(m.error === 'off' ? RTC_OFF : m.error === 'busy' ? 'сервер занят' : 'сервер: ' + m.error, true);
      if (m.type === 'rtc_state' && (m.state === 'failed' || m.state === 'closed') && pc) rtcFailed('связь по UDP пропала');
      if (m.type === 'kicked') { kicked = true; setOverlay(m.ban ? 'Администратор закрыл вам доступ на час.' : 'Администратор отключил вас от сайта.'); }
      return;
    }
    const buf = ev.data, kind = new Uint8Array(buf, 0, 1)[0];
    if (kind === MSG_VIDEO) onVideo(buf); else if (kind === MSG_AUDIO) onAudio(buf);
  };
}
setInterval(() => send({ type: 'ping', t: performance.now() }), 2000);
// tell the server which video we already have — it uses this to keep latency bounded
let lastVideoTs = null;
setInterval(() => { if (lastVideoTs != null) send({ type: 'ack', ts: lastVideoTs }); }, 100);

const STATE_RU = {
  offline: 'Домашний компьютер не на связи', idle: 'Консоль на связи (ожидание)', connecting: 'Подключаемся к PS5…',
  waking: 'Будим PS5…', streaming: 'Трансляция идёт', error: 'Ошибка',
  switching: 'Переподключаемся…', busy: 'Консоль занята',
};
const PRESET_RU = { high: 'Высокое', medium: 'Среднее', low: 'Низкое', min: 'Минимум' };
function setStatus(s) {
  lastStatus = { ...lastStatus, ...s };
  const st = lastStatus.state || 'offline';
  if (typeof rtcOnPreset === 'function' && st === 'streaming') rtcOnPreset(lastStatus.preset);
  $('dot').className = 'dot ' + (st === 'streaming' ? 'ok' : st === 'offline' || st === 'error' ? 'bad' : 'warn');
  let t = STATE_RU[st] || st;
  if (lastStatus.agent === false && st !== 'offline') t = STATE_RU.offline;
  $('stxt').textContent = t + (lastStatus.detail && st !== 'streaming' ? ' — ' + lastStatus.detail : '');
  $('stxt').title = lastStatus.detail || '';
  const parts = [];
  if (st === 'streaming') parts.push(`${lastStatus.fps || 0} к/с`, `${((lastStatus.kbps || 0) / 1000).toFixed(1)} Мбит/с`);
  if (rtt) parts.push(`пинг ${Math.round(rtt)} мс`);
  if (st === 'streaming') parts.push(via === 'rtc' ? 'WebRTC' + (rtcInfo && rtcInfo.loss >= 1 ? ` (потери ${rtcInfo.loss}%)` : '') : 'WebSocket');
  if (lastStatus.preset) parts.push(PRESET_RU[lastStatus.preset] || lastStatus.preset);
  if ((lastStatus.viewers || 0) > 1) parts.push(`👥 ${lastStatus.viewers} смотрят`);
  $('stats').textContent = parts.join(' · ');
  $('recChip').classList.toggle('hidden', !(lastStatus.recording && st === 'streaming'));
  renderQuality();
  if (!me.approved) setOverlay('Ждём, пока администратор пустит вас на сайт…');
  else if (st !== 'streaming' && !gotFrame) setOverlay($('stxt').textContent);
}
function setOverlay(t) { if (t) { $('otext').textContent = t; $('overlay').classList.remove('hidden'); } else $('overlay').classList.add('hidden'); }

// ------------------------------------------------------------------ video (WebCodecs)
const canvas = $('video'), ctx2d = canvas.getContext('2d', { alpha: false, desynchronized: true });
const HAS_WEBCODECS = 'VideoDecoder' in window && 'EncodedVideoChunk' in window;
let screenEl = canvas;
let vdec = null, vConfigured = false, gotFrame = false, waitingKey = true, slowResets = 0;

function avcCodecFromSps(sps) { const h = (n) => n.toString(16).padStart(2, '0'); return 'avc1.' + h(sps[1]) + h(sps[2]) + h(sps[3]); }
function findSps(data) {
  for (let i = 0; i + 4 < data.length; i++) {
    if (data[i] === 0 && data[i + 1] === 0 && data[i + 2] === 1 && (data[i + 3] & 0x1f) === 7) return data.subarray(i + 3, i + 7);
  }
  return null;
}
function frameShown() { if (!gotFrame) { gotFrame = true; setOverlay(null); } }
function makeDecoder() {
  return new VideoDecoder({
    output: (frame) => {
      if (canvas.width !== frame.displayWidth || canvas.height !== frame.displayHeight) { canvas.width = frame.displayWidth; canvas.height = frame.displayHeight; }
      ctx2d.drawImage(frame, 0, 0);
      frame.close();
      frameShown();
      if (window.__frameHook) window.__frameHook(canvas);
    },
    error: (e) => { console.warn('decoder error', e); resetVideo(); askKey(); },
  });
}
function resetVideo() {
  try { if (vdec && vdec.state !== 'closed') vdec.close(); } catch {}
  vdec = null; vConfigured = false; waitingKey = true;
}
let lastAsk = 0;
function askKey() { const n = performance.now(); if (n - lastAsk > 700) { lastAsk = n; send({ type: 'keyframe' }); } }

function onVideo(buf) {
  const dv = new DataView(buf);
  const key = (dv.getUint8(1) & 1) === 1, ts = dv.getUint32(2);
  lastVideoTs = ts;
  const data = new Uint8Array(buf, 6);
  if (!HAS_WEBCODECS) return;
  if (!vdec) vdec = makeDecoder();
  if (waitingKey) { if (!key) { askKey(); return; } waitingKey = false; }
  if (!vConfigured) {
    const sps = findSps(data);
    if (!sps) { waitingKey = true; askKey(); return; }
    try { vdec.configure({ codec: avcCodecFromSps(sps), optimizeForLatency: true }); vConfigured = true; }
    catch (e) { console.warn(e); resetVideo(); return; }
  }
  // decoder is >0.5 s behind (slow phone) — jump to a fresh keyframe instead of lagging forever
  if (vdec.decodeQueueSize > 30) { slowResets++; resetVideo(); askKey(); if (slowResets === 3) suggestLower('Телефон не успевает показывать видео'); return; }
  try { vdec.decode(new EncodedVideoChunk({ type: key ? 'key' : 'delta', timestamp: ts * 1000, data })); }
  catch (e) { console.warn(e); resetVideo(); askKey(); }
}

const NO_VIDEO_TEXT = 'Этот браузер не умеет показывать видео (нет ни WebRTC, ни WebCodecs). Откройте сайт в Chrome, Edge, Яндекс.Браузере, Firefox или Safari 16.4+.';
if (!HAS_WEBCODECS && !('RTCPeerConnection' in window)) setOverlay(NO_VIDEO_TEXT);

// ------------------------------------------------------------------ audio (adaptive jitter buffer)
const HAS_AUDIO = 'AudioDecoder' in window;
let actx = null, adec = null, playAt = 0, soundOn = store.get('sound', true);
let target = 0.08, lastUnderrun = 0;
function startAudio() {
  if (actx || !soundOn || !HAS_AUDIO) return;
  actx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 48000, latencyHint: 'interactive' });
  adec = new AudioDecoder({
    output: (ad) => {
      const n = ad.numberOfFrames, ch = ad.numberOfChannels;
      const b = actx.createBuffer(ch, n, ad.sampleRate);
      for (let c = 0; c < ch; c++) ad.copyTo(b.getChannelData(c), { planeIndex: c, format: 'f32-planar' });
      ad.close();
      const now = actx.currentTime;
      if (playAt < now) { // ran dry → the network is jittery: keep a bigger cushion
        if (playAt > 0) { target = Math.min(0.35, target + 0.04); lastUnderrun = now; }
        playAt = now + target;
      } else if (playAt > now + target + 0.25) { // too much buffered → drop latency back
        playAt = now + target;
      }
      if (now - lastUnderrun > 15 && target > 0.06) { target -= 0.01; lastUnderrun = now; } // slowly shrink when stable
      const src = actx.createBufferSource(); src.buffer = b; src.connect(actx.destination); src.start(playAt);
      playAt += b.duration;
    },
    error: (e) => { console.warn('audio', e); stopAudio(); },
  });
  adec.configure({ codec: 'opus', sampleRate: 48000, numberOfChannels: 2 });
  renderSound();
}
function stopAudio() { try { adec && adec.close(); } catch {} try { actx && actx.close(); } catch {} adec = null; actx = null; playAt = 0; renderSound(); }
function onAudio(buf) {
  if (!adec || adec.state !== 'configured') return;
  const ts = new DataView(buf).getUint32(2);
  try { adec.decode(new EncodedAudioChunk({ type: 'key', timestamp: ts * 1000, data: new Uint8Array(buf, 6) })); } catch {}
}
function audible() { return via === 'rtc' ? !!$('rtcAudio').srcObject && !$('rtcAudio').paused : !!actx && actx.state === 'running'; }
function renderSound() {
  const b = $('bSound');
  if (!HAS_AUDIO && !('RTCPeerConnection' in window)) { b.textContent = '🔇 нет звука'; b.title = 'В этом браузере звук недоступен — используйте Chrome'; b.disabled = true; return; }
  b.textContent = soundOn ? '🔊 Звук' : '🔇 Звук'; b.classList.toggle('on', soundOn);
  $('soundHint').classList.toggle('hidden', !(soundOn && !audible()));
}
$('bSound').onclick = () => { soundOn = !soundOn; store.set('sound', soundOn); soundOn ? startAudio() : stopAudio(); rtcSound(); renderSound(); };
// browsers only allow audio after a user gesture — start on the first tap/click/key
['pointerdown', 'keydown', 'touchend'].forEach((ev) => window.addEventListener(ev, () => {
  if (soundOn && HAS_AUDIO) startAudio();
  rtcSound();
  if (actx && actx.state === 'suspended') actx.resume().then(renderSound);
  else renderSound();
}, { passive: true }));

// ------------------------------------------------------------------ WebRTC (RTP over UDP) — the main media path
// Over the WebSocket (TCP) one lost packet stalls everything behind it, so on mobile / VPN links the picture froze
// for seconds. Over WebRTC the browser asks again for a lost packet (NACK) or for a keyframe (PLI) and goes on.
// If WebRTC can't connect (UDP blocked) or nothing gets decoded, the page falls back to the WebSocket path above.
// Signalling (offer/answer) goes over the same WebSocket; the server needs no STUN/TURN (it has a public IP).
const rtcVideo = $('rtcVideo'), rtcAudio = $('rtcAudio');
const HAS_RTC = 'RTCPeerConnection' in window;
let mediaPref = store.get('mediaVia', 'auto'); // 'auto' — WebRTC first; 'ws' — WebSocket only
let via = 'ws';                                // where the picture comes from right now: 'rtc' | 'ws'
let pc = null, rtcGen = 0, rtcTimer = null, rtcPoll = null, rtcBroken = '', rtcRetries = 0, rtcFrames = 0, rtcInfo = null;

const RTC_OFF = 'выключен на сервере';
function wantRtc() { return HAS_RTC && mediaPref === 'auto' && !rtcBroken; }
function showScreen(el) {
  screenEl = el;
  canvas.classList.toggle('hidden', el !== canvas);
  rtcVideo.classList.toggle('hidden', el !== rtcVideo);
}
function opusStereo(sdp) { // ask for stereo Opus (the PS5 sends stereo); without it Chrome may decode mono
  const m = /a=rtpmap:(\d+) opus\/48000\/2/i.exec(sdp);
  return m ? sdp.replace(new RegExp(`(a=fmtp:${m[1]} [^\r\n]*)`), (l) => (/stereo=1/.test(l) ? l : l + ';stereo=1')) : sdp;
}
function iceGathered(p, ms) {
  return new Promise((res) => {
    if (p.iceGatheringState === 'complete') { res(); return; }
    const t = setTimeout(res, ms);
    p.addEventListener('icegatheringstatechange', () => { if (p.iceGatheringState === 'complete') { clearTimeout(t); res(); } });
  });
}
function stopRtc() {
  rtcGen++; clearTimeout(rtcTimer); clearInterval(rtcPoll);
  if (pc) { try { pc.close(); } catch {} pc = null; }
  rtcVideo.srcObject = null; rtcAudio.srcObject = null; rtcFrames = 0;
}
async function startRtc() {
  stopRtc();
  const gen = rtcGen;
  try {
    const p = pc = new RTCPeerConnection({ bundlePolicy: 'max-bundle' });
    const vt = p.addTransceiver('video', { direction: 'recvonly' });
    p.addTransceiver('audio', { direction: 'recvonly' });
    try { // the server sends H.264 only — offer just that where the browser lets us choose
      const codecs = RTCRtpReceiver.getCapabilities('video').codecs.filter((c) => /h264|rtx/i.test(c.mimeType));
      if (codecs.some((c) => /h264/i.test(c.mimeType))) vt.setCodecPreferences(codecs);
    } catch {}
    p.ontrack = (e) => {
      if (gen !== rtcGen) return;
      const ms = new MediaStream([e.track]);
      if (e.track.kind === 'video') { rtcVideo.srcObject = ms; rtcVideo.play().catch(() => {}); } else { rtcAudio.srcObject = ms; rtcSound(); }
    };
    p.onconnectionstatechange = () => {
      if (gen !== rtcGen) return;
      if (p.connectionState === 'connected') { clearTimeout(rtcTimer); rtcTimer = setTimeout(() => checkRtcPicture(gen), 8000); }
      else if (p.connectionState === 'failed') rtcFailed('связь по UDP пропала');
      // 'disconnected' is usually a hiccup: ICE recovers by itself or ends in 'failed'
    };
    const offer = await p.createOffer();
    try { await p.setLocalDescription({ type: 'offer', sdp: opusStereo(offer.sdp) }); } catch { await p.setLocalDescription(offer); }
    await iceGathered(p, 2000); // the server takes candidates from the SDP (no trickle)
    if (gen !== rtcGen) return;
    send({ type: 'rtc_offer', sdp: p.localDescription.sdp });
    rtcTimer = setTimeout(() => { if (gen === rtcGen) rtcFailed('не подключается по UDP'); }, 10000);
    // first decoded frame → switch the screen over (works even while the <video> is hidden)
    rtcPoll = setInterval(async () => {
      if (gen !== rtcGen || via === 'rtc') { clearInterval(rtcPoll); return; }
      try { (await p.getStats()).forEach((s) => { if (s.type === 'inbound-rtp' && s.kind === 'video' && s.framesDecoded > 0) useRtc(gen); }); } catch {}
    }, 250);
  } catch (e) { if (gen === rtcGen) rtcFailed('не запускается: ' + e, true); }
}
async function checkRtcPicture(gen) { // connected, but no picture: still waiting for the console, or can't decode
  if (gen !== rtcGen || !pc || via === 'rtc') return;
  if (lastStatus.state !== 'streaming') { rtcTimer = setTimeout(() => checkRtcPicture(gen), 3000); return; }
  let why = 'нет картинки';
  try { (await pc.getStats()).forEach((s) => { if (s.type === 'inbound-rtp' && s.kind === 'video') why = s.packetsReceived ? 'браузер не показывает это видео' : 'видео не доходит по UDP'; }); } catch {}
  rtcFailed(why, true);
}
// The server can't lower the bitrate of the PS5 stream for one viewer. If the link is narrower than the video,
// WebRTC loses most packets and the picture stands still, while the WebSocket path (TCP + frame dropping on the
// server) still shows something — so after ~6 s of that, switch over and suggest a lower quality.
const NARROW = 'интернет уже, чем видео';
let rtcHealth = null, rtcBad = 0;
setInterval(async () => {
  if (via !== 'rtc' || !pc || lastStatus.state !== 'streaming') { rtcBad = 0; rtcHealth = null; return; }
  let v = null;
  try { (await pc.getStats()).forEach((s) => { if (s.type === 'inbound-rtp' && s.kind === 'video') v = s; }); } catch { return; }
  if (!v) return;
  const prev = rtcHealth; rtcHealth = { t: performance.now(), dec: v.framesDecoded || 0, rcv: v.packetsReceived || 0, lost: v.packetsLost || 0 };
  if (!prev) return;
  const dt = (rtcHealth.t - prev.t) / 1000, fps = (rtcHealth.dec - prev.dec) / dt;
  const lost = rtcHealth.lost - prev.lost, got = rtcHealth.rcv - prev.rcv, lossShare = lost / Math.max(1, lost + got);
  rtcBad = fps < 8 && lossShare > 0.2 ? rtcBad + 1 : 0;
  if (rtcBad >= 3) { rtcBad = 0; rtcFailed(NARROW, true); suggestLower('Интернет не тянет видео в этом качестве'); }
}, 2000);
let rtcPreset = null; // after a quality change WebRTC gets another chance
function rtcOnPreset(preset) {
  if (rtcPreset && preset && preset !== rtcPreset && rtcBroken === NARROW && wsOpen && mediaPref === 'auto') { rtcBroken = ''; rtcRetries = 0; startRtc(); }
  if (preset) rtcPreset = preset;
}
function useRtc(gen) {
  if (gen !== rtcGen || via === 'rtc') return;
  via = 'rtc'; rtcRetries = 0; clearTimeout(rtcTimer); clearInterval(rtcPoll);
  send({ type: 'media', via: 'rtc' }); // stop the socket copy, if the server was sending one
  showScreen(rtcVideo); resetVideo(); frameShown(); rtcSound(); renderVia();
}
function useWs(note) {
  const was = via;
  via = 'ws';
  send({ type: 'media', via: 'ws' }); // the server sends a fresh keyframe over the socket
  showScreen(canvas);
  if (was === 'rtc') { gotFrame = false; waitingKey = true; setOverlay(note || 'Переключаемся на запасной канал…'); }
  if (!HAS_WEBCODECS) setOverlay(NO_VIDEO_TEXT);
  rtcSound(); renderVia();
}
function rtcFailed(reason, permanent) {
  if (!pc && via !== 'rtc') return; // already handled
  console.warn('WebRTC:', reason);
  const worked = via === 'rtc';
  stopRtc(); rtcInfo = null;
  if (!permanent && worked && rtcRetries < 3 && wsOpen && wantRtc()) { // network switch etc.: socket now, WebRTC again soon
    rtcRetries++;
    useWs('Связь прервалась — переподключаем видео…');
    setTimeout(() => { if (wsOpen && wantRtc() && via === 'ws' && !pc) startRtc(); }, 1500 * rtcRetries);
    return;
  }
  rtcBroken = reason; // this page stays on the WebSocket (reload to try WebRTC again)
  useWs();
  if (mediaPref === 'auto' && reason !== RTC_OFF) toast(`Видео идёт через запасной канал (WebSocket): WebRTC — ${reason}`);
}
function rtcSound() {
  rtcAudio.muted = !soundOn || via !== 'rtc';
  if (soundOn && via === 'rtc' && rtcAudio.srcObject && rtcAudio.paused) rtcAudio.play().then(renderSound, renderSound);
  renderSound();
}
function renderVia() {
  document.querySelectorAll('#mediaVia [data-via]').forEach((b) => b.classList.toggle('on', b.dataset.via === mediaPref));
  const i = rtcInfo;
  $('viaInfo').textContent = !HAS_RTC ? 'Этот браузер не поддерживает WebRTC — видео идёт через WebSocket.'
    : via === 'rtc' ? `Сейчас: WebRTC${i ? ` · потери ${i.loss}% · повторных пакетов ${i.nacks} · запросов кадра ${i.pli}` : ''}`
      : `Сейчас: WebSocket${rtcBroken ? ` (WebRTC: ${rtcBroken})` : ''}`;
}
document.querySelectorAll('#mediaVia [data-via]').forEach((b) => {
  b.onclick = () => {
    mediaPref = b.dataset.via; store.set('mediaVia', mediaPref); rtcBroken = ''; rtcRetries = 0;
    if (mediaPref === 'ws') { stopRtc(); useWs(); toast('Видео: WebSocket'); } else if (via !== 'rtc' && !pc && wsOpen) { startRtc(); toast('Видео: подключаем WebRTC…'); }
    renderVia();
  };
});
// every frame shown by the <video> (freeze / latency measurements in tests hook in here)
if (rtcVideo.requestVideoFrameCallback) {
  const onRtcFrame = () => { rtcFrames++; if (via === 'rtc' && window.__frameHook) window.__frameHook(rtcVideo); rtcVideo.requestVideoFrameCallback(onRtcFrame); };
  rtcVideo.requestVideoFrameCallback(onRtcFrame);
}
window.__media = () => ({ via, pref: mediaPref, broken: rtcBroken, frames: rtcFrames, rtc: rtcInfo, pc: pc ? pc.connectionState : null });
renderVia();
renderSound();

// ------------------------------------------------------------------ quality
const PRESETS = ['high', 'medium', 'low', 'min'];
// Auto-lowering is off by default: every quality switch reconnects the PS5 (10–20 s without picture for everyone).
let autoQ = store.get('autoQ2', false), lastSwitch = 0, lastSuggest = 0, congestion = [];
$('autoQ').checked = autoQ;
$('autoQ').onchange = (e) => { autoQ = e.target.checked; store.set('autoQ2', autoQ); };
function renderQuality() {
  document.querySelectorAll('#quality [data-q]').forEach((b) => b.classList.toggle('on', b.dataset.q === lastStatus.preset));
}
function setQuality(p) {
  if (p === lastStatus.preset) return;
  lastSwitch = performance.now(); congestion = [];
  send({ type: 'quality', preset: p }); toast(`Качество: ${PRESET_RU[p]} — переключаем, это займёт 10–20 секунд…`);
}
document.querySelectorAll('#quality [data-q]').forEach((b) => { b.onclick = () => setQuality(b.dataset.q); });
function nextLower() { const i = PRESETS.indexOf(lastStatus.preset || 'high'); return i >= 0 && i < PRESETS.length - 1 ? PRESETS[i + 1] : null; }
function suggestLower(reason) {
  const nl = nextLower(); if (!nl) return;
  const now = performance.now();
  if (now - lastSwitch < 90000 || now - lastSuggest < 60000) return; // don't nag / don't flap
  lastSuggest = now;
  if (autoQ && me.can_control) { toast(`${reason} — снижаю качество до «${PRESET_RU[nl]}»`); setQuality(nl); }
  else toast(`${reason}. Если картинка часто замирает: ⚙ → качество «${PRESET_RU[nl]}» (переключение займёт 10–20 с)`);
}
function onCongestion() {
  const now = performance.now();
  congestion = congestion.filter((t) => now - t < 45000); congestion.push(now);
  if (congestion.length >= 4) suggestLower('Интернет не успевает за видео');
}

// ------------------------------------------------------------------ input model
const BUTTONS = ['cross', 'circle', 'square', 'triangle', 'l1', 'r1', 'l2', 'r2', 'l3', 'r3', 'up', 'down', 'left', 'right', 'options', 'share', 'ps', 'touchpad'];
const LABELS = {
  cross: '✕ Крест', circle: '◯ Круг', square: '□ Квадрат', triangle: '△ Треугольник', l1: 'L1', r1: 'R1', l2: 'L2', r2: 'R2',
  l3: 'L3 (нажать левый стик)', r3: 'R3 (нажать правый стик)', up: 'Крестовина ↑', down: 'Крестовина ↓', left: 'Крестовина ←', right: 'Крестовина →',
  options: 'Options', share: 'Create (Share)', ps: 'Кнопка PS', touchpad: 'Тачпад (нажатие)',
  ls_up: 'Левый стик ↑', ls_down: 'Левый стик ↓', ls_left: 'Левый стик ←', ls_right: 'Левый стик →',
  rs_up: 'Правый стик ↑', rs_down: 'Правый стик ↓', rs_left: 'Правый стик ←', rs_right: 'Правый стик →',
};
const DEFAULT_KEYS = {
  ls_up: ['KeyW'], ls_down: ['KeyS'], ls_left: ['KeyA'], ls_right: ['KeyD'],
  rs_up: ['KeyI'], rs_down: ['KeyK'], rs_left: ['KeyJ'], rs_right: ['KeyL'],
  up: ['ArrowUp'], down: ['ArrowDown'], left: ['ArrowLeft'], right: ['ArrowRight'],
  cross: ['Space', 'Enter'], circle: ['Backspace', 'KeyC'], square: ['KeyR'], triangle: ['KeyF'],
  l1: ['KeyQ'], r1: ['KeyE'], l2: ['ShiftLeft', 'KeyZ'], r2: ['KeyX'],
  l3: ['KeyV'], r3: ['KeyB'], options: ['KeyO'], share: ['KeyP'], touchpad: ['KeyT'], ps: ['KeyH'],
};
const ORDER = ['ls_up', 'ls_down', 'ls_left', 'ls_right', 'rs_up', 'rs_down', 'rs_left', 'rs_right',
  'cross', 'circle', 'square', 'triangle', 'l1', 'r1', 'l2', 'r2', 'l3', 'r3', 'up', 'down', 'left', 'right', 'options', 'share', 'touchpad', 'ps'];
// GTA 6 — like GTA V on PC. No Ctrl anywhere: Ctrl+W closes the browser tab and pages can't block it (Firefox).
// Esc can't be used either (browsers reserve it for leaving fullscreen / releasing the mouse).
const GTA_FOOT = {
  ls_up: ['KeyW'], ls_down: ['KeyS'], ls_left: ['KeyA'], ls_right: ['KeyD'],
  rs_up: ['KeyI'], rs_down: ['KeyK'], rs_left: ['KeyJ'], rs_right: ['KeyL'],
  l3: ['ShiftLeft'],            // бег / спринт
  cross: ['KeyC'],              // присесть / стелс (в GTA V на ПК это Ctrl)
  square: ['Space'],            // прыжок / залезть
  circle: ['KeyR'],             // удар / перезарядка
  triangle: ['KeyF'],           // сесть в машину
  l1: ['Tab'],                  // колесо оружия
  r1: ['KeyQ'],                 // укрытие
  l2: ['KeyZ'], r2: ['KeyX'],   // прицел / выстрел (+ ПКМ / ЛКМ в режиме мыши)
  r3: ['KeyB'],                 // взгляд назад
  up: ['ArrowUp'], down: ['ArrowDown'], left: ['ArrowLeft'], right: ['ArrowRight'],  // телефон / меню персонажа / радио
  touchpad: ['KeyV'],           // вид камеры
  options: ['KeyP'],            // пауза / карта
  share: ['F1'],                // клип / скрин
  ps: ['KeyH'],
};
const GTA_CAR = {
  ls_up: [], ls_down: [], ls_left: ['KeyA'], ls_right: ['KeyD'],   // руль
  rs_up: ['KeyI'], rs_down: ['KeyK'], rs_left: ['KeyJ'], rs_right: ['KeyL'],
  r2: ['KeyW'],                 // газ
  l2: ['KeyS'],                 // тормоз / задний ход
  r1: ['Space'],                // ручник
  l1: ['KeyQ'],                 // стрельба из машины
  cross: ['KeyX'],              // пригнуться
  square: ['Tab', 'KeyR'],      // смена оружия
  l3: ['KeyE'],                 // клаксон
  triangle: ['KeyF'],           // выйти из машины
  circle: ['Backspace'],
  r3: ['KeyC'],                 // взгляд назад
  up: ['ArrowUp'], down: ['ArrowDown'], left: ['ArrowLeft'], right: ['ArrowRight'],
  touchpad: ['KeyV'], options: ['KeyP'], share: ['F1'], ps: ['KeyH'],
};
const KEY_PRESETS = {
  standard: { name: 'Стандарт', modes: { main: DEFAULT_KEYS } },
  gta6: { name: 'GTA 6', modes: { foot: GTA_FOOT, car: GTA_CAR } },
};
const MODE_TOGGLE = 'Backquote'; // клавиша Ё / ` — пешком ⇄ в машине
let kbPreset = KEY_PRESETS[store.get('kbPreset', 'standard')] ? store.get('kbPreset', 'standard') : 'standard';
let kbMode = store.get('kbMode', 'foot');
let keymap = {};
function curMode() { return kbPreset === 'gta6' ? kbMode : 'main'; }
function keymapKey() { return kbPreset === 'standard' ? 'keymap' : `keymap:${kbPreset}:${curMode()}`; }
function loadKeymap() {
  keymap = store.get(keymapKey(), null) || structuredClone(KEY_PRESETS[kbPreset].modes[curMode()]);
  for (const k of ORDER) if (!keymap[k]) keymap[k] = [];
}
function saveKeymap() { store.set(keymapKey(), keymap); }
loadKeymap();

const sources = { kb: newSrc(), mouse: newSrc(), pad: newSrc(), touch: newSrc() };
function newSrc() { return { btn: new Set(), ls: [0, 0], rs: [0, 0] }; }
const sent = { btn: new Set(), ls: [0, 0], rs: [0, 0] };
function merged() {
  const btn = new Set(); let ls = [0, 0], rs = [0, 0];
  for (const s of Object.values(sources)) {
    s.btn.forEach((b) => btn.add(b));
    if (Math.hypot(...s.ls) > Math.hypot(...ls)) ls = s.ls;
    if (Math.hypot(...s.rs) > Math.hypot(...rs)) rs = s.rs;
  }
  return { btn, ls, rs };
}
let lastStickSend = 0, lastSpectatorToast = 0;
function flush(force) {
  if (!me.can_control) {
    if (merged().btn.size && performance.now() - lastSpectatorToast > 4000) {
      lastSpectatorToast = performance.now();
      toast(me.approved ? 'Сейчас вы зритель. Нажмите «🙋 Хочу поиграть» — админ даст управление.' : 'Ждём одобрения администратора');
    }
    sent.btn = new Set(); sent.ls = [0, 0]; sent.rs = [0, 0];
    return;
  }
  const m = merged();
  for (const b of m.btn) if (!sent.btn.has(b)) send({ type: 'btn', name: b, action: 'press' });
  for (const b of sent.btn) if (!m.btn.has(b)) send({ type: 'btn', name: b, action: 'release' });
  sent.btn = m.btn;
  const now = performance.now();
  for (const st of ['ls', 'rs']) {
    const a = m[st], p = sent[st];
    const changed = Math.abs(a[0] - p[0]) > 0.02 || Math.abs(a[1] - p[1]) > 0.02 || ((a[0] === 0 && a[1] === 0) !== (p[0] === 0 && p[1] === 0));
    if (changed && (force || now - lastStickSend > 16)) {
      send({ type: 'stick', stick: st === 'ls' ? 'left' : 'right', x: +a[0].toFixed(3), y: +a[1].toFixed(3) });
      sent[st] = [a[0], a[1]]; lastStickSend = now;
    }
  }
}

// ------------------------------------------------------------------ keyboard
const down = new Set();
let capturing = null;
function kbRecompute() {
  const s = sources.kb; s.btn = new Set();
  const has = (a) => (keymap[a] || []).some((c) => down.has(c));
  for (const b of BUTTONS) if (has(b)) s.btn.add(b);
  s.ls = [(has('ls_right') ? 1 : 0) - (has('ls_left') ? 1 : 0), (has('ls_down') ? 1 : 0) - (has('ls_up') ? 1 : 0)];
  s.rs = [(has('rs_right') ? 1 : 0) - (has('rs_left') ? 1 : 0), (has('rs_down') ? 1 : 0) - (has('rs_up') ? 1 : 0)];
  for (const st of ['ls', 'rs']) { const v = s[st], n = Math.hypot(...v); if (n > 1) s[st] = [v[0] / n, v[1] / n]; }
  flush(true);
}
function boundCodes() { return new Set(Object.values(keymap).flat()); }
function setMode(mode, silent) {
  if (kbPreset !== 'gta6' || mode === kbMode) return;
  kbMode = mode; store.set('kbMode', kbMode); loadKeymap(); kbRecompute(); renderMode();
  if (!$('keys').classList.contains('hidden')) renderKeys();
  if (!silent) toast(kbMode === 'car' ? '🚗 Раскладка «в машине»: W — газ, S — тормоз, Пробел — ручник (Ё — пешком)' : '🚶 Раскладка «пешком» (Ё — в машину)');
}
function setPreset(p) {
  if (!KEY_PRESETS[p]) return;
  kbPreset = p; store.set('kbPreset', p); loadKeymap(); kbRecompute(); renderMode(); renderKeys();
}
function renderMode() {
  const b = $('bMode');
  b.classList.toggle('hidden', kbPreset !== 'gta6');
  b.textContent = kbMode === 'car' ? '🚗 В машине · Ё' : '🚶 Пешком · Ё';
  b.title = 'GTA 6: переключить раскладку пешком / в машине (клавиша Ё или `)';
}
window.addEventListener('keydown', (e) => {
  if (capturing) {
    e.preventDefault();
    if (e.code !== 'Escape') { for (const k of ORDER) keymap[k] = keymap[k].filter((c) => c !== e.code); keymap[capturing].push(e.code); saveKeymap(); }
    capturing = null; renderKeys(); return;
  }
  if (e.target instanceof HTMLInputElement) return;
  if (e.code === MODE_TOGGLE && kbPreset === 'gta6') { e.preventDefault(); if (!e.repeat) setMode(kbMode === 'car' ? 'foot' : 'car'); return; }
  if ((e.ctrlKey || e.metaKey) && !e.code.startsWith('Control') && !e.code.startsWith('Meta')) {
    // Ctrl+key belongs to the browser (Ctrl+W closes the tab and can't be blocked) — don't treat it as game input
    if (e.code === 'KeyW' && me.can_control) toast('Ctrl+W закрывает вкладку! Не зажимайте Ctrl во время игры.');
    return;
  }
  if (!boundCodes().has(e.code)) return;
  e.preventDefault();
  if (e.repeat) return;
  down.add(e.code); kbRecompute();
});
window.addEventListener('keyup', (e) => { if (down.delete(e.code)) { e.preventDefault(); kbRecompute(); } });
window.addEventListener('blur', () => { down.clear(); for (const s of Object.values(sources)) { s.btn.clear(); s.ls = [0, 0]; s.rs = [0, 0]; } flush(true); });

function keyName(code) {
  const map = { Space: 'Пробел', Enter: 'Enter', Backspace: 'Backspace', ShiftLeft: 'Shift (лев.)', ShiftRight: 'Shift (прав.)',
    ControlLeft: 'Ctrl (лев.)', ControlRight: 'Ctrl (прав.)', AltLeft: 'Alt (лев.)', AltRight: 'Alt (прав.)', Tab: 'Tab', CapsLock: 'Caps Lock',
    ArrowUp: '↑', ArrowDown: '↓', ArrowLeft: '←', ArrowRight: '→', Escape: 'Esc' };
  if (map[code]) return map[code];
  if (code.startsWith('Key')) return code.slice(3);
  if (code.startsWith('Digit')) return code.slice(5);
  if (code.startsWith('Numpad')) return 'Num ' + code.slice(6);
  return code;
}
function renderKeys() {
  document.querySelectorAll('#kPresets [data-p]').forEach((b) => b.classList.toggle('on', b.dataset.p === kbPreset));
  $('kModes').classList.toggle('hidden', kbPreset !== 'gta6');
  document.querySelectorAll('#kModes [data-m]').forEach((b) => b.classList.toggle('on', b.dataset.m === kbMode));
  $('kGtaNote').classList.toggle('hidden', kbPreset !== 'gta6');
  const t = $('ktable'); t.innerHTML = '';
  for (const a of ORDER) {
    const l = document.createElement('div'); l.className = 'lbl'; l.textContent = LABELS[a]; t.appendChild(l);
    const c = document.createElement('div'); c.className = 'chips';
    for (const code of keymap[a]) {
      const b = document.createElement('button'); b.className = 'chip'; b.textContent = keyName(code); b.title = 'Убрать';
      b.onclick = () => { keymap[a] = keymap[a].filter((x) => x !== code); saveKeymap(); renderKeys(); };
      c.appendChild(b);
    }
    const add = document.createElement('button'); add.className = 'chip add' + (capturing === a ? ' wait' : '');
    add.textContent = capturing === a ? 'нажмите клавишу… (Esc — отмена)' : '+';
    add.onclick = () => { capturing = a; renderKeys(); };
    c.appendChild(add); t.appendChild(c);
  }
}
$('kReset').onclick = () => { keymap = structuredClone(KEY_PRESETS[kbPreset].modes[curMode()]); saveKeymap(); kbRecompute(); renderKeys(); };
document.querySelectorAll('#kPresets [data-p]').forEach((b) => { b.onclick = () => setPreset(b.dataset.p); });
document.querySelectorAll('#kModes [data-m]').forEach((b) => { b.onclick = () => setMode(b.dataset.m, true); });
$('bMode').onclick = () => setMode(kbMode === 'car' ? 'foot' : 'car');
renderMode();

// ------------------------------------------------------------------ mouse (pointer lock → right stick, LMB=R2, RMB=L2)
let mouseMode = store.get('mouseMode', false), mSens = store.get('mouseSens', 1.2);
let mvx = 0, mvy = 0;
$('mSens').value = mSens; $('mSens').oninput = (e) => { mSens = +e.target.value; store.set('mouseSens', mSens); };
function renderMouse() { $('bMouse').classList.toggle('on', mouseMode); document.body.classList.toggle('mouse', mouseMode); }
$('bMouse').onclick = () => { mouseMode = !mouseMode; store.set('mouseMode', mouseMode); renderMouse(); if (!mouseMode && document.pointerLockElement) document.exitPointerLock(); };
renderMouse();
$('stage').addEventListener('click', (e) => { if (mouseMode && !document.pointerLockElement && e.target === screenEl && screenEl.requestPointerLock) screenEl.requestPointerLock(); });
$('stage').addEventListener('contextmenu', (e) => e.preventDefault());
const locked = () => document.pointerLockElement === screenEl;
document.addEventListener('mousemove', (e) => { if (locked()) { mvx += e.movementX; mvy += e.movementY; } });
const mouseBtn = (b) => (b === 2 ? 'l2' : b === 0 ? 'r2' : 'r3');
document.addEventListener('mousedown', (e) => { if (!locked()) return; e.preventDefault(); sources.mouse.btn.add(mouseBtn(e.button)); flush(true); });
document.addEventListener('mouseup', (e) => { if (!locked()) return; sources.mouse.btn.delete(mouseBtn(e.button)); flush(true); });
document.addEventListener('pointerlockchange', () => { if (!document.pointerLockElement) { sources.mouse = newSrc(); flush(true); } });
function mouseTick(dt) {
  if (!locked()) return;
  const k = 0.012 * mSens / Math.max(dt, 1) * 16;
  const x = Math.max(-1, Math.min(1, mvx * k)), y = Math.max(-1, Math.min(1, mvy * k)); mvx = 0; mvy = 0;
  const s = sources.mouse.rs;
  sources.mouse.rs = [s[0] * 0.5 + x * 0.5, s[1] * 0.5 + y * 0.5];
  if (Math.hypot(...sources.mouse.rs) < 0.03) sources.mouse.rs = [0, 0];
}

// ------------------------------------------------------------------ gamepad
const PAD_MAP = ['cross', 'circle', 'square', 'triangle', 'l1', 'r1', 'l2', 'r2', 'share', 'options', 'l3', 'r3', 'up', 'down', 'left', 'right', 'ps', 'touchpad'];
const dz = (v) => (Math.abs(v) < 0.08 ? 0 : v);
function padTick() {
  const pads = navigator.getGamepads ? navigator.getGamepads() : [];
  const s = sources.pad; s.btn = new Set(); s.ls = [0, 0]; s.rs = [0, 0];
  for (const p of pads) {
    if (!p || !p.connected) continue;
    p.buttons.forEach((b, i) => { if (PAD_MAP[i] && (b.pressed || b.value > 0.35)) s.btn.add(PAD_MAP[i]); });
    if (p.axes.length >= 4) {
      const l = [dz(p.axes[0]), dz(p.axes[1])], r = [dz(p.axes[2]), dz(p.axes[3])];
      if (Math.hypot(...l) > Math.hypot(...s.ls)) s.ls = l;
      if (Math.hypot(...r) > Math.hypot(...s.rs)) s.rs = r;
    }
  }
}
window.addEventListener('gamepadconnected', (e) => toast(`Геймпад подключён: ${e.gamepad.id.split('(')[0].trim()}`));

// ------------------------------------------------------------------ touch pad
const isTouch = matchMedia('(pointer: coarse)').matches;
let touchOn = store.get('touchOn', isTouch);
function renderTouch() { $('pad').classList.toggle('hidden', !touchOn); $('bTouch').classList.toggle('on', touchOn); }
$('bTouch').onclick = () => { touchOn = !touchOn; store.set('touchOn', touchOn); renderTouch(); };
renderTouch();
document.querySelectorAll('#pad [data-btn]').forEach((el) => {
  const b = el.dataset.btn;
  const on = (e) => { e.preventDefault(); el.setPointerCapture?.(e.pointerId); el.classList.add('down'); sources.touch.btn.add(b); flush(true); if (navigator.vibrate) navigator.vibrate(8); };
  const off = (e) => { e.preventDefault(); el.classList.remove('down'); sources.touch.btn.delete(b); flush(true); };
  el.addEventListener('pointerdown', on); el.addEventListener('pointerup', off); el.addEventListener('pointercancel', off); el.addEventListener('lostpointercapture', off);
});
document.querySelectorAll('#pad .stick').forEach((el) => {
  const knob = el.querySelector('.knob'), which = el.dataset.stick === 'left' ? 'ls' : 'rs';
  let id = null;
  const move = (e) => {
    const r = el.getBoundingClientRect(), R = r.width / 2;
    let x = (e.clientX - r.left - R) / R, y = (e.clientY - r.top - R) / R;
    const n = Math.hypot(x, y); if (n > 1) { x /= n; y /= n; }
    knob.style.transform = `translate(${x * R * 0.6}px, ${y * R * 0.6}px)`;
    sources.touch[which] = [x, y]; flush();
  };
  el.addEventListener('pointerdown', (e) => { e.preventDefault(); id = e.pointerId; el.setPointerCapture(id); move(e); });
  el.addEventListener('pointermove', (e) => { if (e.pointerId === id) move(e); });
  const end = (e) => { if (e.pointerId !== id) return; id = null; knob.style.transform = ''; sources.touch[which] = [0, 0]; flush(true); };
  el.addEventListener('pointerup', end); el.addEventListener('pointercancel', end);
});

// ------------------------------------------------------------------ main loop
let lastT = performance.now();
function tick(t) { const dt = t - lastT; lastT = t; padTick(); mouseTick(dt); flush(); requestAnimationFrame(tick); }
requestAnimationFrame(tick);

// ------------------------------------------------------------------ sheets & misc UI
function toast(text) {
  const d = document.createElement('div'); d.textContent = text;
  Object.assign(d.style, { position: 'fixed', left: '50%', bottom: '24px', transform: 'translateX(-50%)', background: '#1c2130', maxWidth: 'calc(100% - 32px)',
    border: '1px solid #262c38', padding: '8px 14px', borderRadius: '10px', zIndex: 50, textAlign: 'center' });
  document.body.appendChild(d); setTimeout(() => d.remove(), 3500);
}
const SHEETS = ['help', 'keys', 'settings', 'admin'];
function openSheet(id) { for (const s of SHEETS) $(s).classList.toggle('hidden', s !== id || !$(s).classList.contains('hidden')); if (id === 'keys') renderKeys(); }
document.querySelectorAll('[data-close]').forEach((b) => { b.onclick = () => { b.closest('.sheet').classList.add('hidden'); capturing = null; }; });
$('bHelp').onclick = () => openSheet('help');
$('bKeys').onclick = () => openSheet('keys');
$('bSettings').onclick = () => openSheet('settings');
$('bAdmin').onclick = () => openSheet('admin');
if (!store.get('helpSeen', false)) { openSheet('help'); store.set('helpSeen', true); }

$('bFull').onclick = async () => {
  if (document.fullscreenElement) { await document.exitFullscreen(); return; }
  try {
    await document.documentElement.requestFullscreen({ navigationUI: 'hide' });
    screen.orientation?.lock?.('landscape').catch(() => {});
    // Chrome/Edge/Яндекс: in fullscreen the page may capture Ctrl+W, Esc, Tab… (Firefox has no such API)
    navigator.keyboard?.lock?.().catch(() => {});
  } catch {}
};
document.addEventListener('fullscreenchange', () => document.body.classList.toggle('fs', !!document.fullscreenElement));
$('pWake').onclick = () => { send({ type: 'wake' }); toast('Сигнал включения отправлен'); };
$('pStandby').onclick = () => { if (confirm('Перевести PS5 в режим покоя?')) send({ type: 'standby' }); };
$('pKey').onclick = () => { resetVideo(); lastAsk = 0; askKey(); toast('Запрошен новый кадр'); };
$('pLogout').onclick = async () => { allowLeave = true; await fetch('logout', { method: 'POST' }); location.reload(); };
// Accidental Ctrl+W / closing the tab mid-game: ask first. Firefox doesn't let sites block Ctrl+W itself,
// but it does honour this "Leave page?" confirmation.
let allowLeave = false;
window.addEventListener('beforeunload', (e) => {
  if (allowLeave || kicked || idleOut || !wsOpen) return;
  e.preventDefault();
  e.returnValue = '';
});
$('stage').addEventListener('dblclick', () => { if (!mouseMode) $('bFull').click(); });

// ------------------------------------------------------------------ roles
function onYou(m) {
  const wasControl = me.can_control, wasApproved = me.approved;
  me = m;
  const chip = $('roleChip');
  if (m.role === 'admin') { chip.textContent = `👑 ${m.name} · админ`; chip.className = 'chip-role admin'; }
  else if (!m.approved) { chip.textContent = `⏳ ${m.name} · ждёт входа`; chip.className = 'chip-role'; }
  else if (m.can_control) { chip.textContent = `🎮 ${m.name} · играет`; chip.className = 'chip-role play'; }
  else if (m.revoked) { chip.textContent = `👀 ${m.name} · только просмотр (доступ отозван админом)`; chip.className = 'chip-role'; }
  else { chip.textContent = `👀 ${m.name} · зритель` + (m.player ? ` · играет ${m.player}` : ''); chip.className = 'chip-role'; }
  const showWant = m.role !== 'admin' && m.approved && !m.can_control && m.control_mode !== 'all';
  $('bWant').classList.toggle('hidden', !showWant);
  $('bWant').textContent = m.revoked
    ? (m.requested ? '✋ Просьба отправлена админу · отменить' : '🙋 Попросить доступ у админа')
    : m.requested ? `✋ Вы ${m.queue_pos || '?'}-й в очереди · выйти` : (m.queue_len ? `🙋 Встать в очередь (${m.queue_len} ждут)` : '🙋 Хочу поиграть');
  $('recChip').classList.toggle('hidden', !m.recording);
  $('bGiveUp').classList.toggle('hidden', !(m.can_control && m.role !== 'admin' && m.control_mode !== 'all'));
  if (m.requested && m.queue_pos !== me_prev_pos && m.queue_pos) toast(m.queue_pos === 1 ? 'Вы следующий в очереди' : `Вы ${m.queue_pos}-й в очереди`);
  me_prev_pos = m.queue_pos;
  $('bWant').classList.toggle('on', !!m.requested);
  $('bAdmin').classList.toggle('hidden', m.role !== 'admin');
  document.body.classList.toggle('spectator', !m.can_control);
  if (m.can_control && !wasControl && m.role !== 'admin') toast('🎮 Вам дали управление — играйте!');
  if (!m.can_control && wasControl && m.role !== 'admin') toast(m.revoked ? 'Администратор отозвал у вас управление — можно только смотреть' : 'Управление передано другому игроку');
  if (m.approved && !wasApproved) { setOverlay('Ждём картинку с консоли…'); toast('Администратор пустил вас'); }
  if (!m.approved) setOverlay('Ждём, пока администратор пустит вас на сайт…');
}
let me_prev_pos = 0;
$('bWant').onclick = () => send({ type: 'want_play', on: !me.requested });
$('bGiveUp').onclick = () => { if (confirm('Закончить игру и отдать управление следующему?')) send({ type: 'give_up' }); };
// tell the server we're still here (pages with no interaction for 30 min get disconnected)
let lastActive = 0;
function markActive() { const n = performance.now(); if (n - lastActive > 20000) { lastActive = n; send({ type: 'active' }); } }
['pointerdown', 'keydown', 'touchstart', 'wheel'].forEach((ev) => window.addEventListener(ev, markActive, { passive: true }));
window.addEventListener('gamepadconnected', markActive);

// ------------------------------------------------------------------ admin panel
const EV_RU = {
  login: 'вошёл', login_failed: 'неверный пароль', logout: 'вышел', join: 'открыл сайт', waiting: 'ждёт одобрения',
  leave: 'ушёл', wants_to_play: 'хочет поиграть', control: '', kick: 'выкинут', ban: 'забанен на час', unban: 'разбанен',
  approved: 'пущен', settings: 'настройки', quality: 'качество', quality_request: 'выбрал качество',
  agent_online: 'домашний ПК на связи', agent_offline: 'домашний ПК отключился', wake: 'включил консоль', standby: 'усыпил консоль',
  played: '🎮 сыграл', revoked: '⛔ доступ отозван', restored: 'доступ возвращён', recording: '● запись в файл', idle_kick: 'отключён за бездействие',
  afk: 'бездействие', webrtc: 'видео по WebRTC',
};
function esc(t) { return String(t ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }
function ago(sec) { const m = Math.floor(sec / 60); return m < 1 ? `${sec} с` : m < 60 ? `${m} мин` : `${Math.floor(m / 60)} ч ${m % 60} мин`; }
function logLine(e) {
  const what = e.ev === 'control'
    ? (e.name ? `🎮 играет ${e.name} (${e.detail})` : `🎮 ${e.detail}`)
    : `${e.name ? e.name + ' — ' : ''}${EV_RU[e.ev] || e.ev}${e.detail ? ' · ' + e.detail : ''}`;
  return `<div class="ev-${esc(e.ev)}">${esc(e.t.slice(5))}  ${esc(what)}${e.ip ? '  <span class="muted">' + esc(e.ip) + (e.geo ? ' · ' + esc(e.geo) : '') + '</span>' : ''}</div>`;
}
function userRow(u) {
  const ips = Object.entries(u.ips || {}).sort((a, b) => (b[1].last || '').localeCompare(a[1].last || ''));
  const ipTxt = ips.slice(0, 4).map(([ip, r]) => `${esc(ip)}${r.geo ? ' <span class="geo">(' + esc(r.geo) + ')</span>' : ''}`).join(', ')
    + (ips.length > 4 ? ` и ещё ${ips.length - 4}` : '');
  const top = Object.entries(u.buttons || {}).sort((a, b) => b[1] - a[1]).slice(0, 5)
    .map(([b, n]) => `${({ cross: '✕', circle: '◯', square: '□', triangle: '△' })[b] || b.toUpperCase()} ${n}`).join(', ');
  const playMin = Math.round((u.play_sec || 0) / 60);
  return `<div class="person"><div class="who"><b>${esc(u.name)}</b><span class="tag">последний раз ${esc((u.last || '').slice(5, 16))}</span>
    <div class="meta">входов ${u.logins || 0} · заходов ${u.visits || 0} · играл ${playMin} мин (${u.plays || 0} раз) · нажатий ${u.presses || 0}${top ? ' — ' + esc(top) : ''}</div>
    <div class="meta">${ipTxt}</div><div class="meta">${esc((u.devices || []).join(', '))} · впервые ${esc((u.first || '').slice(0, 16))}</div></div></div>`;
}
const shownLog = new Set();
const logKey = (e) => `${e.t}|${e.ev}|${e.name}|${e.detail}`;
function addLog(e) {
  const box = $('aLog'); if (!box) return;
  if (shownLog.has(logKey(e))) return; // already part of the last full admin_state
  shownLog.add(logKey(e));
  box.insertAdjacentHTML('afterbegin', logLine(e));
  if (me.role === 'admin' && (e.ev === 'waiting' || e.ev === 'wants_to_play')) {
    toast(e.ev === 'waiting' ? `🔔 ${e.name} хочет войти — откройте 👑 Админку` : `🔔 ${e.name} хочет поиграть`);
    if (navigator.vibrate) navigator.vibrate([60, 40, 60]);
  }
}
function personRow(p, now, acts) {
  const tags = [p.role === 'admin' ? '<span class="tag">админ</span>' : '',
    p.playing && p.role !== 'admin' ? '<span class="tag play">играет</span>' : '',
    p.tabs > 1 ? `<span class="tag">${p.tabs} вкладки</span>` : '',
    p.queue_pos ? `<span class="tag">${p.queue_pos}-й в очереди</span>` : '',
    p.revoked ? '<span class="tag off">доступ отозван</span>' : ''].join('');
  return `<div class="person"><div class="who"><b>${esc(p.name)}</b>${tags}
    <div class="meta">${esc(p.device)} · ${esc(p.ip)}${p.geo ? ' <span class="geo">(' + esc(p.geo) + ')</span>' : ''} · на сайте ${ago(now - p.since)}${p.idle > 60 ? ` · неактивен ${ago(p.idle)}` : ''}${p.via === 'webrtc' ? ` · WebRTC${p.rtc ? ` (пинг ${p.rtc.rtt} мс, потери ${p.rtc.loss}%)` : ''}` : ' · WebSocket'}${p.lag ? ` · задержка ${p.lag} мс` : ''}${p.presses ? ` · нажатий сейчас ${p.presses}` : ''}</div></div>
    <div class="acts">${acts}</div></div>`;
}
function renderAdmin(st) {
  $('aEntry').value = st.settings.entry; $('aControl').value = st.settings.control;
  $('aQueue').value = st.settings.queue || 'auto'; $('aIdle').value = String(st.settings.idle_min ?? 5);
  $('aAutoplay').value = String(st.settings.autoplay !== false); $('aRecord').value = String(st.settings.record !== false);
  const r = st.recording || {};
  $('aRecInfo').textContent = st.settings.record === false ? 'Запись выключена.'
    : (r.on ? `● Сейчас идёт запись: ${r.file || ''}` : 'Запись начнётся вместе со следующей трансляцией.')
      + (r.dir ? ` Папка на компе: ${r.dir}` : '') + (r.used_gb != null ? ` (занято ${r.used_gb} ГБ)` : '');
  $('aUsers').innerHTML = (st.users || []).map(userRow).join('');
  $('aUsersN').textContent = `(${(st.users || []).length})`;
  const now = st.now, people = st.people;
  const waiting = people.filter((p) => !p.approved);
  const requests = people.filter((p) => p.approved && p.requested && !p.playing).sort((a, b) => a.queue_pos - b.queue_pos);
  const online = people.filter((p) => p.approved);
  const id = (p) => esc(p.id);
  $('aWaiting').innerHTML = waiting.map((p) => personRow(p, now,
    `<button class="go" data-a="approve" data-id="${id(p)}">Пустить</button><button class="danger" data-a="deny" data-id="${id(p)}">Отказать</button><button class="danger" data-a="ban" data-id="${id(p)}">Бан на час</button>`)).join('');
  $('aRequests').innerHTML = requests.map((p) => personRow(p, now,
    `<button class="go" data-a="grant" data-id="${id(p)}">🎮 Дать поиграть</button>`)).join('');
  $('aOnline').innerHTML = online.map((p) => personRow(p, now, p.role === 'admin' ? '' :
    (p.player ? `<button class="danger" data-a="revoke" data-id="${id(p)}">⛔ Отозвать доступ</button>`
      : `<button class="go" data-a="grant" data-id="${id(p)}">🎮 Дать поиграть</button>`)
    + (p.revoked ? `<button data-a="restore" data-id="${id(p)}">Вернуть доступ</button>`
      : (!p.player ? `<button data-a="revoke" data-id="${id(p)}" title="Не давать управление, пока не верну">⛔ Только смотреть</button>` : ''))
    + `<button class="danger" data-a="kick" data-id="${id(p)}">Выкинуть</button><button class="danger" data-a="ban" data-id="${id(p)}">Бан на час</button>`)).join('');
  $('aWaitN').textContent = waiting.length ? `(${waiting.length})` : '';
  $('aReqN').textContent = requests.length ? `(${requests.length})` : '';
  $('aOnlineN').textContent = `(${online.length})`;
  const bans = Object.entries(st.bans || {});
  $('aBansWrap').classList.toggle('hidden', !bans.length);
  $('aBans').innerHTML = bans.map(([ip, until]) => `<div class="person"><div class="who"><b>${esc(ip)}</b><div class="meta">ещё ${ago(until - now)}</div></div><div class="acts"><button data-a="unban" data-ip="${esc(ip)}">Снять бан</button></div></div>`).join('');
  $('aLog').innerHTML = st.log.slice().reverse().map(logLine).join('');
  shownLog.clear(); st.log.forEach((e) => shownLog.add(logKey(e)));
  const n = waiting.length + requests.length;
  $('adminBadge').textContent = n; $('adminBadge').classList.toggle('hidden', !n);
}
$('admin').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-a]'); if (!b) return;
  const a = b.dataset.a;
  if ((a === 'kick' || a === 'ban') && !confirm(a === 'ban' ? 'Выкинуть и закрыть доступ с этого IP на час?' : 'Выкинуть этого человека с сайта?')) return;
  send({ type: 'admin', action: a, id: b.dataset.id, ip: b.dataset.ip });
});
$('aEntry').onchange = (e) => send({ type: 'admin', action: 'settings', entry: e.target.value });
$('aControl').onchange = (e) => send({ type: 'admin', action: 'settings', control: e.target.value });
$('aQueue').onchange = (e) => send({ type: 'admin', action: 'settings', queue: e.target.value });
$('aIdle').onchange = (e) => send({ type: 'admin', action: 'settings', idle_min: +e.target.value });
$('aAutoplay').onchange = (e) => send({ type: 'admin', action: 'settings', autoplay: e.target.value === 'true' });
$('aRecord').onchange = (e) => send({ type: 'admin', action: 'settings', record: e.target.value === 'true' });
function onAfk(m) {
  if (m.what === 'control') { toast(`Управление снято: ${m.min} мин без нажатий. Встаньте в очередь снова.`); return; }
  idleOut = true;
  $('otext').innerHTML = `Вы были неактивны ${m.min} мин, поэтому отключены.<br><br><button onclick="location.reload()">Подключиться снова</button>`;
  $('overlay').classList.remove('hidden'); $('overlay').style.pointerEvents = 'auto';
}

connect();
