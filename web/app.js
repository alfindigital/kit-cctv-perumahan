'use strict';
// Dashboard CCTV AI Kit: tayangan langsung (WebRTC), Tampilan AI, kejadian hari ini, dan tombol gerak kamera.
// Semua permintaan menuju dashboard ini sendiri; tidak ada yang dimuat dari internet.

const STATUS_EVERY_MS = 2000;
const EVENTS_EVERY_MS = 5000;
const AI_EVERY_MS = 700;
const RETRY_MS = 5000;
const PTZ_RETRY_MS = 60000;
const ICE_WAIT_MS = 2000;
// Program menghentikan kamera sendiri 5 detik sesudah perintah gerak terakhir. Selama tombol ditahan, perintah gerak
// diulang lebih sering dari itu supaya kamera terus bergerak.
const MOVE_REPEAT_MS = 2000;
// Sambungan tayangan yang gagal sebelum pernah tersambung. Di mode LAN sebabnya biasanya firewall Windows: halaman
// dilayani python, tetapi gambar tayangan dikirim mediamtx, dan keduanya meminta izin sendiri-sendiri.
const UNREACHABLE_TEXT =
  'Gambar tayangan tidak sampai ke perangkat ini. Bila dibuka dari HP atau laptop lain: di komputer yang ' +
  'menjalankan dashboard, izinkan mediamtx di firewall Windows untuk jaringan ini. Mencoba lagi...';

const byId = (id) => document.getElementById(id);
const cards = new Map();
const shownEvents = new Map();

function cameraUrl(card, tail) {
  return '/api/cameras/' + encodeURIComponent(card.key) + '/' + tail;
}

// Setiap perintah membawa header X-Cctvai: tanda bahwa perintah datang dari halaman ini, bukan dari situs lain.
function post(url, body, type) {
  const headers = { 'X-Cctvai': '1' };
  if (type) headers['Content-Type'] = type;
  return fetch(url, { method: 'POST', headers, body });
}

function postJson(url, data) {
  return data === undefined ? post(url) : post(url, JSON.stringify(data), 'application/json');
}

async function reason(response) {
  try {
    const data = await response.json();
    if (typeof data.detail === 'string') return data.detail;
  } catch (error) {
    // Jawaban bukan JSON: cukup sebut kodenya.
  }
  return 'Kode ' + response.status + '.';
}

function show(element, text) {
  element.textContent = text;
  element.hidden = !text;
}

function say(card, mode, text) {
  card.notes[mode] = text;
  if (card.mode === mode) show(card.message, text);
}

function choose(card, mode) {
  card.mode = mode;
  card.showLive.setAttribute('aria-pressed', String(mode === 'langsung'));
  card.showAi.setAttribute('aria-pressed', String(mode === 'ai'));
  card.video.hidden = mode !== 'langsung';
  card.image.hidden = mode !== 'ai';
  show(card.message, card.notes[mode]);
  if (mode === 'ai') refreshImages();
}

function makeCard(camera) {
  const node = byId('kartu-kamera').content.firstElementChild.cloneNode(true);
  const card = {
    key: camera.key,
    name: camera.name,
    badge: node.querySelector('.tanda'),
    video: node.querySelector('.langsung'),
    image: node.querySelector('.ai'),
    message: node.querySelector('.pesan'),
    problem: node.querySelector('.masalah'),
    showLive: node.querySelector('.pilih-langsung'),
    showAi: node.querySelector('.pilih-ai'),
    controls: node.querySelector('.gerak'),
    presets: node.querySelector('.preset'),
    moveMessage: node.querySelector('.gerak-pesan'),
    mode: 'langsung',
    notes: { langsung: '', ai: '' },
    peer: null,
    connecting: false,
    retryAt: 0,
    imageUrl: null,
    imageBusy: false,
    ptzReady: false,
    ptzRetryAt: 0,
    moving: false,
    moveTimer: null,
    lastMove: Promise.resolve(),
  };
  node.querySelector('.nama').textContent = camera.name;
  card.showLive.addEventListener('click', () => choose(card, 'langsung'));
  card.showAi.addEventListener('click', () => choose(card, 'ai'));
  setupMoves(card);
  byId('kamera').append(node);
  cards.set(camera.key, card);
  return card;
}

// Tayangan langsung: browser mengirim tawaran WebRTC (WHEP) ke dashboard, dashboard meneruskannya ke hub.

function gathered(peer) {
  if (peer.iceGatheringState === 'complete') return Promise.resolve();
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ICE_WAIT_MS);
    peer.addEventListener('icegatheringstatechange', () => {
      if (peer.iceGatheringState === 'complete') {
        clearTimeout(timer);
        resolve();
      }
    });
  });
}

function drop(card, peer, text) {
  if (card.peer === peer) card.peer = null;
  peer.close();
  card.video.srcObject = null;
  card.retryAt = Date.now() + RETRY_MS;
  say(card, 'langsung', text);
}

async function connect(card) {
  if (card.connecting || card.peer || Date.now() < card.retryAt) return;
  card.connecting = true;
  const peer = new RTCPeerConnection();
  let reached = false;
  try {
    peer.addTransceiver('video', { direction: 'recvonly' });
    peer.ontrack = (event) => {
      card.video.srcObject = event.streams[0] || new MediaStream([event.track]);
    };
    // Jawaban hub belum berarti gambar mengalir: pesan baru dihapus saat sambungan benar-benar tersambung.
    peer.onconnectionstatechange = () => {
      if (peer.connectionState === 'connected') {
        reached = true;
        say(card, 'langsung', '');
      } else if (peer.connectionState === 'failed') {
        drop(card, peer, reached ? 'Tayangan terputus, menyambung lagi...' : UNREACHABLE_TEXT);
      }
    };
    await peer.setLocalDescription(await peer.createOffer());
    await gathered(peer);
    const response = await post(cameraUrl(card, 'whep'), peer.localDescription.sdp, 'application/sdp');
    if (response.status !== 201) throw new Error(await reason(response));
    await peer.setRemoteDescription({ type: 'answer', sdp: await response.text() });
    card.peer = peer;
    if (!reached) say(card, 'langsung', 'Menyambungkan tayangan...');
  } catch (error) {
    drop(card, peer, 'Tayangan belum tersedia. ' + error.message);
  } finally {
    card.connecting = false;
  }
}

// Keadaan kamera dan deteksi.

async function refreshStatus() {
  let data;
  try {
    const response = await fetch('/api/status');
    if (!response.ok) throw new Error(await reason(response));
    data = await response.json();
  } catch (error) {
    byId('deteksi').textContent = 'Dashboard tidak bisa dihubungi. Pastikan program cctvai masih berjalan.';
    return;
  }
  byId('deteksi').textContent = data.detection.running
    ? 'Deteksi berjalan.'
    : 'Deteksi mati: ' + data.detection.problem + ' Tayangan langsung dan tombol gerak tetap bisa dipakai.';
  for (const camera of data.cameras) {
    const card = cards.get(camera.key) || makeCard(camera);
    const connected = camera.connected;
    card.badge.textContent = connected ? 'Tersambung' : 'Menunggu kamera';
    card.badge.classList.toggle('baik', connected);
    show(card.problem, camera.problem || '');
    if (camera.live) connect(card);
    else if (!card.peer) say(card, 'langsung', 'Menunggu kamera mengirim gambar...');
    if (!card.ptzReady && Date.now() >= card.ptzRetryAt) loadPtz(card);
  }
}

// Tampilan AI: gambar terbaru yang sudah ditandai, hanya diambil saat tampilan itu dipilih.

async function refreshImages() {
  if (document.hidden) return;
  for (const card of cards.values()) {
    if (card.mode !== 'ai' || card.imageBusy) continue;
    card.imageBusy = true;
    try {
      const response = await fetch(cameraUrl(card, 'ai-image'));
      if (response.ok) {
        const url = URL.createObjectURL(await response.blob());
        if (card.imageUrl) URL.revokeObjectURL(card.imageUrl);
        card.imageUrl = url;
        card.image.src = url;
        say(card, 'ai', '');
      } else {
        // Gambar lama tidak dibiarkan tampil seolah masih langsung; alasannya ditulis oleh dashboard.
        card.image.removeAttribute('src');
        if (card.imageUrl) URL.revokeObjectURL(card.imageUrl);
        card.imageUrl = null;
        say(card, 'ai', await reason(response));
      }
    } catch (error) {
      // Dashboard sedang tidak bisa dihubungi; keadaannya sudah ditulis oleh pemeriksaan keadaan.
    } finally {
      card.imageBusy = false;
    }
  }
}

// Kejadian hari ini, terbaru di atas. Baris yang tidak berubah dibiarkan, supaya fotonya tidak diunduh ulang.

function eventNode(item) {
  const node = document.createElement('li');
  node.className = 'kejadian-item';
  if (item.photo) {
    const photo = document.createElement('img');
    photo.loading = 'lazy';
    photo.alt = 'Foto ' + item.label + ' di ' + item.camera_name + ' pukul ' + item.started;
    photo.src = item.photo + '?v=' + encodeURIComponent(item.score + '-' + (item.ended || ''));
    node.append(photo);
  }
  const text = document.createElement('div');
  const title = document.createElement('strong');
  title.textContent = item.label + ' di ' + item.camera_name;
  const when = document.createElement('span');
  const period = item.ended ? item.started + ' sampai ' + item.ended : item.started + ', masih berlangsung';
  when.textContent = period + ', skor ' + item.score + '%';
  text.append(title, when);
  node.append(text);
  return node;
}

async function refreshEvents() {
  let data;
  try {
    const response = await fetch('/api/events');
    if (!response.ok) return;
    data = await response.json();
  } catch (error) {
    return;
  }
  const list = byId('kejadian');
  const seen = new Set();
  let previous = null;
  for (const item of data.events) {
    seen.add(item.id);
    const version = item.score + '|' + item.ended + '|' + item.photo;
    let entry = shownEvents.get(item.id);
    if (!entry || entry.version !== version) {
      const node = eventNode(item);
      if (entry) entry.node.replaceWith(node);
      entry = { node, version };
      shownEvents.set(item.id, entry);
    }
    if (previous === null) {
      if (list.firstChild !== entry.node) list.prepend(entry.node);
    } else if (previous.nextSibling !== entry.node) {
      previous.after(entry.node);
    }
    previous = entry.node;
  }
  for (const [id, entry] of shownEvents) {
    if (!seen.has(id)) {
      entry.node.remove();
      shownEvents.delete(id);
    }
  }
  byId('kejadian-kosong').hidden = data.events.length > 0;
}

// Tombol gerak: kamera bergerak selama tombol ditekan dan berhenti saat dilepas.
// Bila "berhenti" tidak pernah sampai (tab ditutup), program menghentikan kamera sendiri 5 detik sesudah perintah
// gerak terakhir. Karena itu perintah gerak diulang selama tombol ditahan.

async function loadPtz(card) {
  card.ptzRetryAt = Date.now() + PTZ_RETRY_MS;
  try {
    const response = await fetch(cameraUrl(card, 'ptz'));
    if (!response.ok) return;
    const data = await response.json();
    if (!data.available) return;
    card.ptzReady = true;
    card.controls.hidden = false;
    for (const preset of data.presets) {
      const option = document.createElement('option');
      option.value = preset.token;
      option.textContent = preset.name || preset.token;
      card.presets.append(option);
    }
    card.presets.hidden = data.presets.length === 0;
  } catch (error) {
    // Dicoba lagi pada pemeriksaan keadaan berikutnya.
  }
}

async function sendMove(card, url, data) {
  const response = await postJson(url, data);
  show(card.moveMessage, response.status === 204 ? '' : await reason(response));
}

function startMove(card, direction) {
  if (card.moving) return;
  card.moving = true;
  let busy = false;
  // Ulangan dilewati selama perintah sebelumnya belum dijawab, supaya perintah tidak menumpuk.
  const send = () => {
    if (busy) return;
    busy = true;
    card.lastMove = sendMove(card, cameraUrl(card, 'move'), { direction })
      .catch(() => {})
      .finally(() => {
        busy = false;
      });
  };
  send();
  card.moveTimer = setInterval(send, MOVE_REPEAT_MS);
}

async function stopMove(card) {
  if (!card.moving) return;
  card.moving = false;
  clearInterval(card.moveTimer);
  await card.lastMove;
  await sendMove(card, cameraUrl(card, 'stop')).catch(() => {});
}

function setupMoves(card) {
  for (const button of card.controls.querySelectorAll('[data-arah]')) {
    const direction = button.dataset.arah;
    button.addEventListener('pointerdown', (event) => {
      event.preventDefault();
      startMove(card, direction);
    });
    for (const name of ['pointerup', 'pointerleave', 'pointercancel']) {
      button.addEventListener(name, () => stopMove(card));
    }
    button.addEventListener('keydown', (event) => {
      if ((event.key === 'Enter' || event.key === ' ') && !event.repeat) {
        event.preventDefault();
        startMove(card, direction);
      }
    });
    button.addEventListener('keyup', (event) => {
      if (event.key === 'Enter' || event.key === ' ') stopMove(card);
    });
    button.addEventListener('blur', () => stopMove(card));
  }
  card.controls.querySelector('.berhenti').addEventListener('click', () => {
    card.moving = false;
    clearInterval(card.moveTimer);
    sendMove(card, cameraUrl(card, 'stop')).catch(() => {});
  });
  card.presets.addEventListener('change', () => {
    const token = card.presets.value;
    card.presets.value = '';
    if (token) sendMove(card, cameraUrl(card, 'preset'), { token }).catch(() => {});
  });
}

async function every(task, ms) {
  try {
    await task();
  } finally {
    setTimeout(() => every(task, ms), ms);
  }
}

every(refreshStatus, STATUS_EVERY_MS);
every(refreshEvents, EVENTS_EVERY_MS);
every(refreshImages, AI_EVERY_MS);
