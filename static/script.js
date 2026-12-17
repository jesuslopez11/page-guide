const $ = id => document.getElementById(id);

// Remembers the "pages at a time" choice across visits (new tab, tomorrow,
// after closing the browser) — this is just a per-browser preference, not
// reading progress, so localStorage is the right place for it rather than
// the server.
function loadPagesPerStepPref() {
  try {
    const saved = parseInt(localStorage.getItem('pagesPerStep'), 10);
    if (saved === 1 || saved === 2 || saved === 3) return saved;
  } catch { /* private browsing or storage disabled — just use the default */ }
  return 1;
}

// Remembers which depth mode (Short/Medium/Recap) was last picked, the same
// way pagesPerStep is — otherwise every reload/reopen reset back to Recap
// regardless of what was actually selected before closing the app.
function loadModePref() {
  try {
    const saved = localStorage.getItem('mode');
    if (saved === 'short' || saved === 'medium' || saved === 'recap') return saved;
  } catch { /* private browsing or storage disabled — just use the default */ }
  return 'recap';
}

const state = {
  contentId:     null,
  contentHash:   null,  // identifies the book in the saved library, independent of this session's content_id
  pages:         [],   // [{index, title, page_num}]
  overview:      '',   // generated once on upload — what this book is about
  currentIndex:  0,
  pagesPerStep:  loadPagesPerStepPref(),   // how many pages get bundled into one explanation
  mode:          loadModePref(),
  language:      'english',
  cache:         {},   // `${index}-${mode}-${language}` => markdown string
  summaryCache:  {},   // pageIndex => summary after reading that page
  summary:       '',   // rolling "story so far" summary
  glossaryCache: {},   // pageIndex => glossary snapshot after reading that page
  glossary:      {},   // { term: definition } of invented names/terms/concepts so far
  nextTeaser:    '',   // first few words of the next page
  streaming:     false,
  hasPageImages: false,
  documentUrl:   '',
  autoPlay:      false,
  autoPlayText:  false, // same idea as autoPlay, but for the raw page text instead of the AI explanation
};

// ── Audio / TTS ────────────────────────────────────────────────────────────────
let playbackSpeed = 1.0;
let activeBtn = null;
let currentTTSAudio = null;    // the <audio> element when playing a server-generated voice
let currentTTSAudioURL = null; // its blob: URL, so it can be released when done with it

// The browser's own voice is free but often sounds robotic. If a real voice
// key (Google/ElevenLabs) is configured on the server, every read-aloud
// button should quietly use that instead — checked once here, so nothing
// else about how the buttons are used has to change.
let serverTTSAvailable = false;
fetch('/tts/available')
  .then(r => r.ok ? r.json() : { available: false })
  .then(data => { serverTTSAvailable = !!data.available; })
  .catch(() => {});

// Voices load asynchronously in most browsers — cache them as soon as they're
// ready so picking a Spanish voice doesn't race an empty list on first use.
let cachedVoices = speechSynthesis.getVoices();
speechSynthesis.onvoiceschanged = () => { cachedVoices = speechSynthesis.getVoices(); };

function pickVoice(lang) {
  const voices = cachedVoices.length ? cachedVoices : speechSynthesis.getVoices();
  if (!voices.length) return null;
  const exact = voices.find(v => v.lang.toLowerCase() === lang.toLowerCase());
  if (exact) return exact;
  const base = lang.split('-')[0].toLowerCase();
  return voices.find(v => v.lang.toLowerCase().startsWith(base)) || null;
}

function stopAudio() {
  if (currentUtterance) {
    currentUtterance.onend = null;
    currentUtterance.onerror = null;
    currentUtterance.onboundary = null;
    currentUtterance = null;
  }
  browserVoicePaused = false;
  speechSynthesis.cancel();
  stopBrowserNudge();
  if (currentTTSAudio) {
    currentTTSAudio.pause();
    currentTTSAudio = null;
  }
  if (currentTTSAudioURL) {
    URL.revokeObjectURL(currentTTSAudioURL);
    currentTTSAudioURL = null;
  }
  activeBtn = null;
  document.querySelectorAll('.tts-btn').forEach(btn => {
    btn.disabled = false;
    btn.dataset.playing = '';
    btn.textContent = btn.dataset.label;
  });
  const panel = document.getElementById('reading-panel');
  if (panel) panel.remove();
  document.getElementById('tts-error')?.remove();
  setSkipButtonsEnabled(false);
  repeatArmed = false;
  updateRepeatButtonVisual();
}

function showTTSError(msg) {
  document.getElementById('tts-error')?.remove();
  const bar = document.getElementById('tts-bar');
  if (!bar) return;
  const el = document.createElement('div');
  el.id = 'tts-error';
  el.className = 'tts-error';
  el.textContent = `⚠️ ${msg}`;
  bar.parentNode.insertBefore(el, bar.nextSibling);
}

// Where the live word-highlight panel belongs normally lives next to the
// main page's own TTS bar — but audio started from the peek popup needs
// that same panel to appear INSIDE the popup instead, or it visually
// "leaks" out into the main page behind it. Peek sets this before playing
// and clears it when closed; everywhere else, leaving it unset keeps the
// original main-page behavior exactly as it was.
let ttsPanelHost = null;

function showReadingPanel(words) {
  document.getElementById('reading-panel')?.remove();
  const panel = document.createElement('div');
  panel.id = 'reading-panel';
  panel.className = 'reading-panel';
  panel.innerHTML = words.map((w, i) =>
    `<span class="word" data-i="${i}">${w}</span>`
  ).join(' ');

  if (ttsPanelHost) {
    ttsPanelHost.innerHTML = '';
    ttsPanelHost.appendChild(panel);
    return panel;
  }

  const bar = document.getElementById('tts-bar');
  // The overview box's own play button can be used before the page's TTS
  // bar exists yet (while the explanation is still loading) — fall back to
  // just appending to the output area instead of crashing on a missing bar.
  if (bar) {
    bar.parentNode.insertBefore(panel, bar);
  } else {
    output.appendChild(panel);
  }
  // This panel appearing pushes the TTS buttons further down the page,
  // past wherever the last scroll landed — re-land at the bottom so
  // pressing play doesn't require an extra manual nudge to see them.
  output.scrollTop = output.scrollHeight;
  return panel;
}

function highlightWordByIndex(panel, index) {
  panel.querySelectorAll('.word.active').forEach(s => s.classList.remove('active'));
  const span = panel.querySelector(`[data-i="${index}"]`);
  if (span) {
    span.classList.add('active');
    span.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }
}

// The browser's speech engine has no concept of "seek to a timestamp" like a
// video/audio player does — the only way to jump around is to cancel what's
// playing and start a brand new utterance from a different point in the
// text. These track enough state to make that possible: the full word list
// for whatever's currently playing, roughly how many words-per-second it's
// actually speaking at (so "skip 5 seconds" means something), and which
// word the last skip/play started from so boundary events (word-by-word
// progress callbacks) can be translated back into an absolute position.
let ttsWords              = [];
let ttsWordIndex          = 0;
let ttsUtteranceStartWord = 0;
let ttsWordsThisUtterance = 0;
let ttsPlayStartTime      = 0;
let ttsOnEnd              = null;
let lastBoundaryTime      = 0; // last time a word actually started being spoken
let repeatArmed           = false; // "repeat one" toggle — replay once when this page finishes, then behave normally

// Chrome (and some other browsers) have a long-standing bug where the
// browser's own speech engine silently stops mid-utterance after roughly 15
// seconds of continuous speech — exactly the "words keep highlighting, then
// the audio just cuts out" symptom. Pausing and immediately resuming resets
// whatever internal timer causes this, without actually interrupting what's
// being said, so this "nudges" it every few seconds while it's genuinely
// speaking (never while the reader has deliberately paused it themselves).
let browserNudgeInterval = null;
function stopBrowserNudge() {
  if (browserNudgeInterval) { clearInterval(browserNudgeInterval); browserNudgeInterval = null; }
}

// The browser's native pause()/resume() pairing is itself unreliable —
// resuming after sitting paused a while can come back glitchy, or not come
// back at all. So "pause" here doesn't call the browser's pause() at all —
// it fully stops the utterance (remembering exactly which word to pick back
// up from) and "resume" just restarts cleanly from there, same mechanism
// the skip buttons already use. currentUtterance's handlers are cleared
// first so this intentional stop doesn't get reported as a real end/error.
let currentUtterance = null;
let browserVoicePaused = false;
function pauseBrowserVoice() {
  if (currentUtterance) {
    currentUtterance.onend = null;
    currentUtterance.onerror = null;
    currentUtterance.onboundary = null;
  }
  stopBrowserNudge();
  speechSynthesis.cancel();
  browserVoicePaused = true;
}

function estimateWordsPerSecond() {
  // Not enough data yet to measure the real pace — fall back to a typical
  // speaking rate, scaled by the chosen playback speed.
  if (ttsWordsThisUtterance < 3) return 2.5 * playbackSpeed;
  const elapsedSeconds = (Date.now() - ttsPlayStartTime) / 1000;
  return elapsedSeconds > 0 ? ttsWordsThisUtterance / elapsedSeconds : 2.5 * playbackSpeed;
}

function speakFromWord(btn, startWordIndex, onEnd) {
  if (serverTTSAvailable) {
    speakFromWordServer(btn, startWordIndex, onEnd);
  } else {
    speakFromWordBrowser(btn, startWordIndex, onEnd);
  }
}

function speakFromWordBrowser(btn, startWordIndex, onEnd) {
  // Cancelling an utterance that's still mid-speech fires ITS onend/onerror
  // a moment later — if those handlers are still attached, that stale event
  // wrongly tears down everything (removes the panel, resets the button) a
  // split second after the new utterance below has already started talking.
  // This used to only matter for rare explicit actions (skip, resume); now
  // that the anti-cutoff nudge restarts every 10 seconds, it was happening
  // constantly. Silencing the old utterance's handlers first means
  // cancelling it is inert — exactly like pauseBrowserVoice() already does.
  if (currentUtterance) {
    currentUtterance.onend = null;
    currentUtterance.onerror = null;
    currentUtterance.onboundary = null;
  }
  speechSynthesis.cancel();
  stopBrowserNudge();
  browserVoicePaused = false;
  const panel = document.getElementById('reading-panel') || showReadingPanel(ttsWords);

  const remainingText = ttsWords.slice(startWordIndex).join(' ');
  const utterance = new SpeechSynthesisUtterance(remainingText);
  currentUtterance = utterance;
  utterance.rate = playbackSpeed;

  const lang = state.language === 'spanish' ? 'es-MX' : 'en-US';
  utterance.lang = lang;
  const voice = pickVoice(lang);
  if (voice) utterance.voice = voice;

  ttsUtteranceStartWord = startWordIndex;
  ttsWordIndex          = startWordIndex;
  ttsWordsThisUtterance = 0;
  ttsPlayStartTime      = Date.now();
  ttsOnEnd              = onEnd;

  utterance.onboundary = e => {
    if (e.name !== 'word') return;
    lastBoundaryTime = Date.now();
    ttsWordsThisUtterance++;
    ttsWordIndex = ttsUtteranceStartWord + ttsWordsThisUtterance - 1;
    highlightWordByIndex(panel, ttsWordIndex);
  };

  utterance.onend = () => {
    stopBrowserNudge();
    // "Repeat" is armed like a music player's repeat-one button — it doesn't
    // jump anywhere when clicked, it just waits for this page to finish
    // naturally, replays it exactly once, then (since it's disarmed right
    // here) behaves completely normally after that — advancing to the next
    // page if auto-play is chaining, same as if repeat had never been used.
    if (repeatArmed) {
      repeatArmed = false;
      updateRepeatButtonVisual();
      speakFromWordBrowser(btn, 0, onEnd);
      return;
    }
    panel.remove();
    btn.disabled = false;
    btn.dataset.playing = '';
    btn.textContent = btn.dataset.label;
    activeBtn = null;
    setSkipButtonsEnabled(false);
    if (onEnd) onEnd(false);
  };

  utterance.onerror = event => {
    stopBrowserNudge();
    panel.remove();
    btn.disabled = false;
    btn.dataset.playing = '';
    btn.textContent = btn.dataset.label;
    activeBtn = null;
    setSkipButtonsEnabled(false);
    // "canceled"/"interrupted" just means something else (a skip, a pause,
    // navigating to a new page) intentionally stopped this one — not a
    // real failure, so don't scare the reader with an error for those.
    const reason = event && event.error;
    if (reason && reason !== 'canceled' && reason !== 'interrupted') {
      showTTSError(`Couldn't read this aloud (${reason}) — tap the button to try again.`);
    }
    if (onEnd) onEnd(true);
  };

  activeBtn = btn;
  btn.dataset.playing = '1';
  btn.textContent = '⏸ Pause';
  setSkipButtonsEnabled(true);
  // Calling speak() in the very same tick as a cancel() is a well-known way
  // for the new utterance to silently never start on some browsers (most
  // notably mobile Safari — exactly the "it just stopped playing" symptom
  // this is meant to fix). A short delay lets the engine fully settle
  // after the cancel() above before accepting the next utterance.
  setTimeout(() => {
    // Only actually start it if this is still the thing that's supposed to
    // be playing — something else (navigating away, another skip, stopping
    // playback entirely) may have taken over during that short delay.
    if (activeBtn !== btn) return;
    speechSynthesis.speak(utterance);
    lastBoundaryTime = Date.now();
    // Chrome's 15-second bug used to be "fixed" with a blind restart every
    // 10 seconds regardless of what was happening — but restarting mid-word
    // cuts it off and then says the same word again from the start, which
    // is exactly the stutter this caused. A word normally starts every well
    // under a second, so going several seconds with no new word is a
    // reliable sign speech has actually gone silent (the real bug) rather
    // than just mid-word — only restart then, so a restart never interrupts
    // audio that's genuinely still playing.
    browserNudgeInterval = setInterval(() => {
      if (activeBtn !== btn || browserVoicePaused) return;
      if (Date.now() - lastBoundaryTime > 4000) {
        speakFromWordBrowser(btn, ttsWordIndex, ttsOnEnd);
      }
    }, 2000);
  }, 60);
}

// Same contract as speakFromWordBrowser (same btn/panel/repeat/onEnd
// behavior), but the actual audio comes from the server's real voice
// (Google/ElevenLabs) instead of the browser's own. Real audio means real
// seeking — skipSeconds() below just moves audio.currentTime directly
// instead of restarting from an estimated word position.
async function speakFromWordServer(btn, startWordIndex, onEnd) {
  if (currentTTSAudio) { currentTTSAudio.pause(); currentTTSAudio = null; }
  if (currentTTSAudioURL) { URL.revokeObjectURL(currentTTSAudioURL); currentTTSAudioURL = null; }
  const panel = document.getElementById('reading-panel') || showReadingPanel(ttsWords);

  ttsUtteranceStartWord = startWordIndex;
  ttsWordIndex          = startWordIndex;
  ttsOnEnd              = onEnd;

  const remainingText = ttsWords.slice(startWordIndex).join(' ');

  activeBtn = btn;
  btn.dataset.playing = '1';
  btn.disabled = true;
  btn.textContent = '⏳ Loading…';

  let audioUrl;
  try {
    const res = await fetch('/tts', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ text: remainingText, language: state.language }),
    });
    if (activeBtn !== btn) return; // superseded by a newer play/stop while this was in flight
    if (!res.ok) throw new Error(`status ${res.status}`);
    const blob = await res.blob();
    audioUrl = URL.createObjectURL(blob);
  } catch {
    btn.disabled = false;
    btn.dataset.playing = '';
    btn.textContent = btn.dataset.label;
    activeBtn = null;
    panel.remove();
    showTTSError("Couldn't reach the better voice — tap the button to try again.");
    if (onEnd) onEnd(true);
    return;
  }

  const audio = new Audio(audioUrl);
  audio.playbackRate = playbackSpeed;
  currentTTSAudio = audio;
  currentTTSAudioURL = audioUrl;

  // Unlike the browser engine, real audio has no per-word timing info —
  // Google doesn't tell us when each word starts, so this estimates word
  // position from elapsed-time-vs-duration. It's not perfectly precise
  // (real speech isn't a steady pace), but following an approximate
  // highlight beats following none at all.
  const wordsInClip = ttsWords.length - startWordIndex;
  audio.ontimeupdate = () => {
    if (!audio.duration || !isFinite(audio.duration)) return;
    const progressed = Math.floor((audio.currentTime / audio.duration) * wordsInClip);
    ttsWordIndex = Math.min(startWordIndex + progressed, ttsWords.length - 1);
    highlightWordByIndex(panel, ttsWordIndex);
  };

  audio.onended = () => {
    if (currentTTSAudioURL) { URL.revokeObjectURL(currentTTSAudioURL); currentTTSAudioURL = null; }
    // Same "repeat one" behavior as the browser engine — see the comment on
    // speakFromWordBrowser's onend for why this waits instead of jumping.
    if (repeatArmed) {
      repeatArmed = false;
      updateRepeatButtonVisual();
      speakFromWordServer(btn, 0, onEnd);
      return;
    }
    panel.remove();
    btn.disabled = false;
    btn.dataset.playing = '';
    btn.textContent = btn.dataset.label;
    activeBtn = null;
    currentTTSAudio = null;
    setSkipButtonsEnabled(false);
    if (onEnd) onEnd(false);
  };

  audio.onerror = () => {
    if (currentTTSAudioURL) { URL.revokeObjectURL(currentTTSAudioURL); currentTTSAudioURL = null; }
    panel.remove();
    btn.disabled = false;
    btn.dataset.playing = '';
    btn.textContent = btn.dataset.label;
    activeBtn = null;
    currentTTSAudio = null;
    setSkipButtonsEnabled(false);
    showTTSError("Couldn't play that aloud — tap the button to try again.");
    if (onEnd) onEnd(true);
  };

  btn.disabled = false;
  btn.textContent = '⏸ Pause';
  setSkipButtonsEnabled(true);
  audio.play().catch(() => {
    if (activeBtn !== btn) return;
    btn.dataset.playing = '';
    btn.textContent = btn.dataset.label;
    activeBtn = null;
    setSkipButtonsEnabled(false);
    showTTSError('Playback was blocked — tap the button again to start it.');
    if (onEnd) onEnd(true);
  });
}

function skipSeconds(deltaSeconds) {
  if (!activeBtn) return;
  if (currentTTSAudio) {
    // Real audio supports real seeking — no need to restart anything.
    const d = currentTTSAudio.duration;
    currentTTSAudio.currentTime = Math.max(0, Math.min(
      currentTTSAudio.currentTime + deltaSeconds,
      isFinite(d) ? d : currentTTSAudio.currentTime + deltaSeconds
    ));
    return;
  }
  if (!ttsWords.length) return;
  const wordDelta = Math.max(1, Math.round(estimateWordsPerSecond() * Math.abs(deltaSeconds)));
  const target = Math.max(0, Math.min(ttsWordIndex + (deltaSeconds < 0 ? -wordDelta : wordDelta), ttsWords.length - 1));
  speakFromWord(activeBtn, target, ttsOnEnd);
}

// "Got distracted, didn't catch that" button — like a music player's
// repeat-one toggle. Clicking it doesn't jump anywhere right away; it just
// arms a one-time replay for whenever the current page finishes on its own.
// Click again to disarm it before it triggers.
function toggleRepeat() {
  if (!activeBtn) return;
  repeatArmed = !repeatArmed;
  updateRepeatButtonVisual();
}

function updateRepeatButtonVisual() {
  const btn = document.getElementById('tts-repeat');
  if (btn) btn.classList.toggle('active', repeatArmed);
}

function setSkipButtonsEnabled(enabled) {
  const back   = document.getElementById('tts-skip-back');
  const fwd    = document.getElementById('tts-skip-forward');
  const repeat = document.getElementById('tts-repeat');
  if (back)   back.disabled   = !enabled;
  if (fwd)    fwd.disabled    = !enabled;
  if (repeat) repeat.disabled = !enabled;
}

function speakText(btn, text, onEnd) {
  if (btn.dataset.playing === '1') {
    if (currentTTSAudio) {
      if (currentTTSAudio.paused) {
        currentTTSAudio.play();
        btn.textContent = '⏸ Pause';
      } else {
        currentTTSAudio.pause();
        btn.textContent = '▶ Resume';
      }
    } else if (browserVoicePaused) {
      // The browser's own pause()/resume() pairing is unreliable — resuming
      // after sitting paused a while can come back stuttering, or silent.
      // Restarting cleanly from the exact word we left off on (the same
      // trick the skip buttons use) sidesteps that entirely.
      speakFromWordBrowser(btn, ttsWordIndex, ttsOnEnd);
    } else {
      pauseBrowserVoice();
      btn.textContent = '▶ Resume';
    }
    return;
  }

  stopAudio();
  ttsWords = text.trim().split(/\s+/);
  speakFromWord(btn, 0, onEnd);
}

function ttsPlay(btn, text, onEnd) {
  speakText(btn, text, onEnd);
}

// Lets the reader hear the "where you are" recap (or the book overview,
// before anything's been read yet) without having to open the page itself —
// a quick way to decide whether they actually need to read it.
function playOverviewAloud(btn) {
  const text = state.summary || state.overview;
  if (!text) return;
  ttsPlay(btn, text);
}

// A 1-2 sentence gist of just whatever's currently on screen (however many
// pages "pages at a time" is set to) — not the whole-book rolling summary,
// just this bit, fast enough to decide whether to actually read it or skip
// ahead. Nothing here gets cached or saved anywhere; it's generated fresh
// each time, same as the explanation itself would be.
async function playSkimAloud(btn) {
  if (btn.dataset.playing === '1') { ttsPlay(btn, ''); return; }
  btn.textContent = '⏳ Loading…';
  btn.disabled = true;
  try {
    const step = getForwardStep(state.currentIndex);
    const res = await fetch('/skim', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({
        content_id:   state.contentId,
        page_indices: step,
        summary:      state.summary,
        language:     state.language,
      }),
    });
    btn.disabled = false;
    btn.textContent = btn.dataset.label;
    if (!res.ok) {
      showTTSError("Couldn't get a quick skim — tap the button to try again.");
      return;
    }
    const data = await res.json();
    ttsPlay(btn, data.summary);
  } catch {
    btn.disabled = false;
    btn.textContent = btn.dataset.label;
    showTTSError("Couldn't reach the server for a quick skim — check your connection and try again.");
  }
}

function addTTSBar(explanationText) {
  document.getElementById('tts-bar')?.remove();
  const bar = document.createElement('div');
  bar.id = 'tts-bar';
  bar.className = 'tts-bar';

  // A copy of the overview box's own quick-listen button, down here in the
  // bottom bar — on a phone, scrolling all the way back up just to tap that
  // small button (then back down again) is a real hassle.
  const btnSummary = document.createElement('button');
  btnSummary.className = 'tts-btn';
  btnSummary.dataset.label = '📍 Read summary';
  btnSummary.textContent   = '📍 Read summary';
  btnSummary.onclick = () => playOverviewAloud(btnSummary);

  const btnExp = document.createElement('button');
  btnExp.className = 'tts-btn';
  btnExp.id = 'tts-read-explanation';
  btnExp.dataset.label = '🔊 Read explanation';
  btnExp.textContent   = '🔊 Read explanation';
  btnExp.onclick = () => ttsPlay(btnExp, explanationText);

  const btnPage = document.createElement('button');
  btnPage.className = 'tts-btn';
  btnPage.dataset.label = '📖 Read page text';
  btnPage.textContent   = '📖 Read page text';
  btnPage.onclick = async () => {
    if (btnPage.dataset.playing === '1') { ttsPlay(btnPage, ''); return; }
    btnPage.textContent = '⏳ Loading…';
    btnPage.disabled = true;
    try {
      // Read every page in the current step, not just the first — otherwise
      // grouping 2-3 pages together would silently only read page one aloud.
      const step  = getForwardStep(state.currentIndex);
      const texts = await Promise.all(step.map(async i => {
        const res = await fetch(`/page-text?content_id=${state.contentId}&page_index=${i}`);
        const data = await res.json();
        return data.text;
      }));
      btnPage.disabled = false;
      btnPage.textContent = btnPage.dataset.label;
      ttsPlay(btnPage, texts.join('\n\n'));
    } catch {
      btnPage.disabled = false;
      btnPage.textContent = btnPage.dataset.label;
    }
  };

  // Small on purpose — same idea as the big "Auto-play" button up top, but
  // for the raw page text instead of the explanation, and tucked in here
  // since it's a much less common thing to want.
  const btnAutoPlayText = document.createElement('button');
  btnAutoPlayText.className = 'tts-btn tts-skip-btn' + (state.autoPlayText ? ' active' : '');
  btnAutoPlayText.id = 'tts-autoplay-text';
  btnAutoPlayText.title = "Auto-play page text — reads each page's raw text aloud, then moves to the next";
  // Every .tts-btn gets its label restored from dataset.label whenever
  // audio resets (stopAudio() does this for every button in the bar, not
  // just the one that was playing) — this toggle never set dataset.label
  // at all, so each reset wiped it to nothing. Keep dataset.label in sync
  // with whatever this button should currently say, not just its initial
  // text, since the label itself changes between the on/off states.
  btnAutoPlayText.dataset.label = state.autoPlayText ? '■ Auto' : '▶ Auto';
  btnAutoPlayText.textContent   = btnAutoPlayText.dataset.label;
  btnAutoPlayText.onclick = () => {
    if (state.autoPlayText) stopAutoPlayText();
    else startAutoPlayText(btnPage);
  };

  const btnSkipBack = document.createElement('button');
  btnSkipBack.className = 'tts-btn tts-skip-btn';
  btnSkipBack.id = 'tts-skip-back';
  btnSkipBack.dataset.label = '⏪ 5s';
  btnSkipBack.textContent = btnSkipBack.dataset.label;
  btnSkipBack.disabled = true;
  btnSkipBack.title = 'Go back 5 seconds';
  btnSkipBack.onclick = () => skipSeconds(-5);

  const btnSkipForward = document.createElement('button');
  btnSkipForward.className = 'tts-btn tts-skip-btn';
  btnSkipForward.id = 'tts-skip-forward';
  btnSkipForward.dataset.label = '5s ⏩';
  btnSkipForward.textContent = btnSkipForward.dataset.label;
  btnSkipForward.disabled = true;
  btnSkipForward.title = 'Skip ahead 5 seconds';
  btnSkipForward.onclick = () => skipSeconds(5);

  const btnRepeat = document.createElement('button');
  btnRepeat.className = 'tts-btn tts-skip-btn';
  btnRepeat.id = 'tts-repeat';
  btnRepeat.dataset.label = '🔁 Repeat';
  btnRepeat.textContent = btnRepeat.dataset.label;
  btnRepeat.disabled = true;
  btnRepeat.title = 'Repeat once — when this finishes, it plays once more, then continues as normal';
  btnRepeat.onclick = () => toggleRepeat();

  const speedControl = document.createElement('div');
  speedControl.className = 'speed-control';

  const speedLabel = document.createElement('span');
  speedLabel.className = 'speed-label';
  speedLabel.textContent = `${playbackSpeed.toFixed(1)}x`;

  const slider = document.createElement('input');
  slider.type = 'range';
  slider.min = '0.5';
  slider.max = '2';
  slider.step = '0.1';
  slider.value = playbackSpeed;
  slider.className = 'speed-slider';
  slider.oninput = () => {
    playbackSpeed = parseFloat(slider.value);
    speedLabel.textContent = `${playbackSpeed.toFixed(1)}x`;
    if (currentTTSAudio) currentTTSAudio.playbackRate = playbackSpeed;
  };

  speedControl.appendChild(slider);
  speedControl.appendChild(speedLabel);

  bar.appendChild(btnSummary);
  bar.appendChild(btnExp);
  bar.appendChild(btnPage);
  bar.appendChild(btnAutoPlayText);
  bar.appendChild(btnSkipBack);
  bar.appendChild(btnSkipForward);
  bar.appendChild(btnRepeat);
  bar.appendChild(speedControl);
  output.appendChild(bar);

  // Land on the TTS controls the moment they're ready, instead of leaving
  // the reader to scroll all the way down to them on every single page.
  output.scrollTop = output.scrollHeight;

  // Auto-play: every time a page's explanation finishes loading (fresh
  // stream or cache hit both call addTTSBar), if auto-play is on, read it
  // and chain to the next page when the speech naturally ends.
  if (state.autoPlay) playWithAutoChain(btnExp, explanationText);

  // Same idea, but for the raw page text — see startAutoPlayText().
  if (state.autoPlayText) playPageTextWithAutoChain(btnPage);
}

// Shared by both triggers — the automatic per-page kick-off in addTTSBar()
// above, and the manual "start now" click in startAutoPlay() below — so
// there's exactly one place that wires up the chain-to-next-page callback.
function playWithAutoChain(btn, text) {
  const pageAtStart = state.currentIndex;
  ttsPlay(btn, text, errored => {
    // Guard against a cancelled/stale utterance's end event firing after
    // the user already stopped auto-play or navigated elsewhere by hand.
    if (!state.autoPlay || state.currentIndex !== pageAtStart) return;
    if (errored) { stopAutoPlay(); return; }
    advanceAutoPlay();
  });
}

function startAutoPlay() {
  if (state.autoPlayText) stopAutoPlayText(); // only one auto-play mode at a time
  state.autoPlay = true;
  autoPlayBtn.textContent = '⏹ Stop auto-play';
  autoPlayBtn.classList.add('active');
  // If this page's explanation is already loaded (TTS bar exists), start
  // reading it right now instead of waiting for the next page to trigger
  // addTTSBar's own auto-play check. If it's still streaming, addTTSBar
  // will pick up state.autoPlay once it finishes — nothing more to do here.
  const btnExp = document.getElementById('tts-read-explanation');
  const explanationDiv = document.querySelector('.explanation');
  if (btnExp && explanationDiv && btnExp.dataset.playing !== '1') {
    playWithAutoChain(btnExp, explanationDiv.innerText);
  }
}

function stopAutoPlay() {
  state.autoPlay = false;
  autoPlayBtn.textContent = '▶ Auto-play';
  autoPlayBtn.classList.remove('active');
  stopAudio();
}

// Mirror of startAutoPlay/stopAutoPlay/advanceAutoPlay above, but for the
// raw page text instead of the AI explanation — kept as a small, separate
// toggle in the TTS bar rather than the big top button, since it's a much
// less common thing to want.
function startAutoPlayText(btnPage) {
  if (state.autoPlay) stopAutoPlay(); // only one auto-play mode at a time
  state.autoPlayText = true;
  const toggle = document.getElementById('tts-autoplay-text');
  // dataset.label has to change too, not just textContent — stopAudio()
  // (which runs every time a new utterance starts, cancelling whatever was
  // playing before it) resets every .tts-btn's label FROM dataset.label,
  // so leaving it stale here meant the very next playback would wipe this
  // right back to whatever it was before.
  if (toggle) {
    toggle.dataset.label = '■ Auto';
    toggle.textContent   = toggle.dataset.label;
    toggle.classList.add('active');
  }
  playPageTextWithAutoChain(btnPage);
}

function stopAutoPlayText() {
  state.autoPlayText = false;
  const toggle = document.getElementById('tts-autoplay-text');
  if (toggle) {
    toggle.dataset.label = '▶ Auto';
    toggle.textContent   = toggle.dataset.label;
    toggle.classList.remove('active');
  }
  stopAudio();
}

async function playPageTextWithAutoChain(btn) {
  const pageAtStart = state.currentIndex;
  btn.textContent = '⏳ Loading…';
  btn.disabled = true;
  try {
    const step  = getForwardStep(state.currentIndex);
    const texts = await Promise.all(step.map(async i => {
      const res = await fetch(`/page-text?content_id=${state.contentId}&page_index=${i}`);
      const data = await res.json();
      return data.text;
    }));
    btn.disabled = false;
    btn.textContent = btn.dataset.label;
    ttsPlay(btn, texts.join('\n\n'), errored => {
      // Guard against a cancelled/stale utterance's end event firing after
      // the user already stopped this or navigated elsewhere by hand.
      if (!state.autoPlayText || state.currentIndex !== pageAtStart) return;
      if (errored) { stopAutoPlayText(); return; }
      advanceAutoPlayText();
    });
  } catch {
    btn.disabled = false;
    btn.textContent = btn.dataset.label;
  }
}

// A "step" is the group of consecutive pages explained together, sized by
// state.pagesPerStep. A front-matter (skip) page is always shown alone,
// never bundled with neighbors, so it stays easy to jump to and review on
// its own exactly like before this feature existed.
function getForwardStep(startIndex) {
  const first = state.pages[startIndex];
  if (!first) return [];
  if (first.skip) return [startIndex];
  const result = [startIndex];
  let i = startIndex + 1;
  while (result.length < state.pagesPerStep && i < state.pages.length && !state.pages[i].skip) {
    result.push(i);
    i++;
  }
  return result;
}

// Mirror of getForwardStep, used to find where the PREVIOUS step starts
// when going backward, so Prev and Next stay symmetric regardless of
// pagesPerStep (this is exactly the bug that was fixed for single-page
// front-matter skipping — same fix applies here).
function getBackwardStep(endIndex) {
  const last = state.pages[endIndex];
  if (!last) return [];
  if (last.skip) return [endIndex];
  const result = [endIndex];
  let i = endIndex - 1;
  while (result.length < state.pagesPerStep && i >= 0 && !state.pages[i].skip) {
    result.unshift(i);
    i--;
  }
  return result;
}

function advanceAutoPlay() {
  const step = getForwardStep(state.currentIndex);
  const nextStart = step[step.length - 1] + 1;
  if (nextStart >= state.pages.length) {
    stopAutoPlay(); // reached the end of the book
    return;
  }
  goToPage(nextStart);
}

function advanceAutoPlayText() {
  const step = getForwardStep(state.currentIndex);
  const nextStart = step[step.length - 1] + 1;
  if (nextStart >= state.pages.length) {
    stopAutoPlayText(); // reached the end of the book
    return;
  }
  goToPage(nextStart);
}

// ── DOM refs ──────────────────────────────────────────────────────────────────
const dropZone       = $('drop-zone');
const fileInput      = $('file-input');
const bookSection    = $('book-section');
const bookTitle      = $('book-title');
const bookStats      = $('book-stats');
const jumpInput      = $('jump-input');
const jumpBtn        = $('jump-btn');
const nearbyPages    = $('nearby-pages');
const peekOverlay    = $('peek-overlay');
const peekTitle      = $('peek-title');
const peekBody       = $('peek-body');
const peekClose      = $('peek-close');
const peekReadBtn    = $('peek-read-btn');
const skippedPages   = $('skipped-pages');
const glossaryPanel  = $('glossary-panel');
const depthBtns      = document.querySelectorAll('.depth-btn');
const langBtns       = document.querySelectorAll('.lang-btn');
const pagesPerStepBtns = document.querySelectorAll('.pages-per-step-btn');
const reExplain      = $('re-explain');
const openDocumentBtn = $('open-document');
const autoPlayBtn    = $('auto-play-btn');
const pageNav        = $('page-nav');
const pageLabel      = $('page-label');
const prevBtn        = $('prev-btn');
const nextBtn        = $('next-btn');
const output         = $('output');
const bottomNav      = $('bottom-nav');
const prevBottom     = $('prev-bottom');
const nextBottom     = $('next-bottom');
const menuBtn        = $('menu-btn');
const sidebar        = $('sidebar');
const sidebarOverlay = $('sidebar-overlay');
const urlInput       = $('url-input');
const urlBtn         = $('url-btn');
const librarySection = $('library-section');
const libraryList    = $('library-list');

// ── Mobile sidebar ────────────────────────────────────────────────────────────
function openSidebar()  {
  sidebar.classList.add('open');
  sidebarOverlay.classList.add('visible');
}
function closeSidebar() {
  sidebar.classList.remove('open');
  sidebarOverlay.classList.remove('visible');
}
menuBtn.addEventListener('click', () =>
  sidebar.classList.contains('open') ? closeSidebar() : openSidebar()
);
sidebarOverlay.addEventListener('click', closeSidebar);

// ── Upload ────────────────────────────────────────────────────────────────────
dropZone.addEventListener('click', () => fileInput.click());
fileInput.addEventListener('change', e => { if (e.target.files[0]) upload(e.target.files[0]); });

dropZone.addEventListener('dragover',  e => { e.preventDefault(); dropZone.classList.add('drag-over'); });
dropZone.addEventListener('dragleave', ()  => dropZone.classList.remove('drag-over'));
dropZone.addEventListener('drop', e => {
  e.preventDefault();
  dropZone.classList.remove('drag-over');
  if (e.dataTransfer.files[0]) upload(e.dataTransfer.files[0]);
});

// Tracks an in-flight /upload or /upload-url call so switching language
// mid-upload can cancel it and restart immediately instead of waiting for
// the old language's extraction + overview generation to finish first.
let activeUploadController = null;
let pendingUpload = null; // { type: 'file', file } or { type: 'url', url }

async function upload(file) {
  pendingUpload = { type: 'file', file };
  dropZone.querySelector('.drop-label').textContent = 'Uploading…';
  if (activeUploadController) activeUploadController.abort();
  const controller = new AbortController();
  activeUploadController = controller;

  const fd = new FormData();
  fd.append('file', file);
  fd.append('language', state.language);
  try {
    const res = await fetch('/upload', { method: 'POST', body: fd, signal: controller.signal });
    if (!res.ok) {
      let msg = `Upload failed (${res.status})`;
      try { const err = await res.json(); msg = err.detail || msg; } catch {}
      throw new Error(msg);
    }
    pendingUpload = null;
    initBook(await res.json());
  } catch (err) {
    if (err.name === 'AbortError') return; // superseded by a language-switch retry
    dropZone.querySelector('.drop-label').textContent = `Error: ${err.message}`;
  }
}

urlBtn.addEventListener('click', () => {
  const url = urlInput.value.trim();
  if (url) uploadUrl(url);
});
urlInput.addEventListener('keydown', e => { if (e.key === 'Enter') urlBtn.click(); });

async function uploadUrl(url) {
  pendingUpload = { type: 'url', url };
  dropZone.querySelector('.drop-label').textContent = 'Fetching page…';
  urlBtn.disabled = true;
  if (activeUploadController) activeUploadController.abort();
  const controller = new AbortController();
  activeUploadController = controller;
  try {
    const res = await fetch('/upload-url', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ url, language: state.language }),
      signal:  controller.signal,
    });
    if (!res.ok) {
      let msg = `Fetch failed (${res.status})`;
      try { const err = await res.json(); msg = err.detail || msg; } catch {}
      throw new Error(msg);
    }
    pendingUpload = null;
    initBook(await res.json());
    urlInput.value = '';
  } catch (err) {
    if (err.name === 'AbortError') return; // superseded by a language-switch retry
    dropZone.querySelector('.drop-label').textContent = `Error: ${err.message}`;
  } finally {
    urlBtn.disabled = false;
  }
}

// ── Library (previously uploaded books, saved server-side) ─────────────────────
// Every upload saves a copy of the file itself (not just reading progress),
// so it can be reopened later from any device without re-uploading. This
// list shows every book saved that way; clicking one reopens it instantly.
async function loadLibrary() {
  try {
    const res = await fetch('/library');
    if (!res.ok) return;
    const data = await res.json();
    renderLibrary(data.books || []);
  } catch { /* best-effort — the upload screen still works without this */ }
}

// A consistent color + initials per book, for titles with no real cover
// image (a plain text file) or where generating one failed — so every
// book still looks visually distinct instead of a blank gray square.
function coverPlaceholderColor(title) {
  let hash = 0;
  for (let i = 0; i < title.length; i++) hash = (hash * 31 + title.charCodeAt(i)) | 0;
  const hue = Math.abs(hash) % 360;
  return `hsl(${hue}, 45%, 32%)`;
}
function coverInitials(title) {
  const words = title.trim().split(/\s+/).filter(Boolean);
  if (!words.length) return '?';
  return words.length === 1 ? words[0].slice(0, 2) : words[0][0] + words[1][0];
}

function renderLibrary(books) {
  if (!books.length) {
    librarySection.hidden = true;
    libraryList.innerHTML = '';
    return;
  }
  librarySection.hidden = false;
  libraryList.innerHTML = '';

  books.forEach(book => {
    const row = document.createElement('div');
    row.className = 'library-item' + (book.content_hash === state.contentHash ? ' active' : '');

    const star = document.createElement('button');
    star.className = 'library-star' + (book.is_favorite ? ' active' : '');
    star.title = book.is_favorite ? 'Unfavorite' : 'Open this one automatically next time';
    star.textContent = book.is_favorite ? '⭐' : '☆';
    star.onclick = async e => {
      e.stopPropagation();
      try {
        const res = await fetch('/library/favorite', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ content_hash: book.content_hash }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.saved) {
          alert("Couldn't set that as your automatic book — try again in a moment.");
          return;
        }
      } catch {
        alert("Couldn't reach the server to set that as your automatic book — check your connection and try again.");
        return;
      }
      loadLibrary();
    };

    const canHaveRealCover = book.suffix === '.pdf' || book.suffix === '.cbz';
    const placeholder = document.createElement('div');
    placeholder.className = 'library-cover-placeholder';
    placeholder.style.background = coverPlaceholderColor(book.title);
    placeholder.textContent = coverInitials(book.title);

    if (canHaveRealCover) {
      const cover = document.createElement('img');
      cover.className = 'library-cover';
      cover.loading = 'lazy';
      cover.alt = '';
      cover.src = `/library/cover/${book.content_hash}`;
      // No real cover available (a text-only book slipped through, the
      // render failed, whatever) — fall back to the placeholder instead
      // of a broken image icon.
      cover.onerror = () => cover.replaceWith(placeholder);
      row.appendChild(cover);
    } else {
      row.appendChild(placeholder);
    }

    const info = document.createElement('div');
    info.className = 'library-info';
    const title = document.createElement('div');
    title.className = 'library-title';
    title.textContent = book.title;
    const progress = document.createElement('div');
    progress.className = 'library-progress';
    progress.textContent = typeof book.page_index === 'number' ? `Page ${book.page_index + 1}` : 'Not started';
    info.appendChild(title);
    info.appendChild(progress);

    const del = document.createElement('button');
    del.className = 'library-delete';
    del.title = 'Remove this book from your library';
    del.textContent = '🗑️';
    del.onclick = async e => {
      e.stopPropagation();
      if (!confirm(`Remove "${book.title}" from your library? This can't be undone.`)) return;
      try {
        const res = await fetch('/library/delete', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ content_hash: book.content_hash }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.deleted) {
          alert("Couldn't remove that book — try again in a moment.");
          return;
        }
      } catch {
        alert("Couldn't reach the server to remove that book — check your connection and try again.");
        return;
      }
      loadLibrary();
    };

    row.appendChild(star);
    row.appendChild(info);
    row.appendChild(del);
    row.addEventListener('click', () => openFromLibrary(book.content_hash));
    libraryList.appendChild(row);
  });
}

async function openFromLibrary(contentHash) {
  dropZone.querySelector('.drop-label').textContent = 'Opening…';
  if (activeUploadController) activeUploadController.abort();
  const controller = new AbortController();
  activeUploadController = controller;
  try {
    const res = await fetch('/library/open', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ content_hash: contentHash, language: state.language }),
      signal:  controller.signal,
    });
    if (!res.ok) {
      let msg = `Could not open that book (${res.status})`;
      try { const err = await res.json(); msg = err.detail || msg; } catch {}
      throw new Error(msg);
    }
    initBook(await res.json());
    closeSidebar();
  } catch (err) {
    if (err.name === 'AbortError') return;
    dropZone.querySelector('.drop-label').textContent = `Error: ${err.message}`;
  }
}

function initBook(data) {
  state.contentId    = data.content_id;
  state.contentHash  = data.content_hash || null;
  state.pages        = data.pages;
  state.overview     = data.overview || '';
  state.currentIndex = 0;
  state.cache        = {};
  state.summaryCache = {};
  state.summary      = '';
  state.glossaryCache = {};
  state.glossary     = {};
  state.hasPageImages = data.has_page_images || data.is_comic || false;
  state.documentUrl   = data.document_url || '';

  bookTitle.textContent = data.title;
  bookStats.textContent = `${data.total_pages} readable pages`;
  jumpInput.max = data.last_page_num;

  bookSection.hidden = false;
  pageNav.hidden     = false;
  bottomNav.hidden   = false;
  reExplain.hidden   = false;
  openDocumentBtn.hidden = !state.documentUrl;
  autoPlayBtn.hidden = false;
  stopAutoPlay(); // reset auto-play state/button in case a previous book left it running

  dropZone.querySelector('.drop-label').textContent = 'Drop another file';

  updateSkippedPages();

  // If this book has a remembered page (from any device — matched by the
  // file's own content, not a login), resume there. Otherwise open on the
  // first page that isn't flagged as front-matter boilerplate, rather than
  // always page 0 (a copyright page, say).
  let startIndex;
  if (typeof data.resume_index === 'number' && data.resume_index >= 0 && data.resume_index < state.pages.length) {
    startIndex = data.resume_index;
    // Seed the glossary cache with whatever was saved for this book, so
    // goToPage below picks it straight back up instead of starting empty.
    if (data.resume_glossary && Object.keys(data.resume_glossary).length) {
      state.glossaryCache[startIndex] = data.resume_glossary;
    }
  } else {
    startIndex = 0;
    while (startIndex < state.pages.length - 1 && state.pages[startIndex].skip) {
      startIndex++;
    }
  }
  goToPage(startIndex);
  loadLibrary(); // refresh the list — this book (new or updated) should show up in it
}

// ── Depth selector ────────────────────────────────────────────────────────────
// Reflect the remembered mode preference on load — the HTML always marks
// Recap active by default, which is only right if that's what's actually
// saved.
depthBtns.forEach(b => b.classList.toggle('active', b.dataset.mode === state.mode));

depthBtns.forEach(btn => {
  btn.addEventListener('click', () => {
    depthBtns.forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    state.mode = btn.dataset.mode;
    try { localStorage.setItem('mode', state.mode); } catch { /* ignore */ }
    // Without a book loaded there's nothing to (re)explain yet — switching
    // depth before uploading anything used to still fire the request with
    // content_id: null, which the server correctly rejects as invalid.
    if (state.contentId) loadPage(state.currentIndex, true);
  });
});

langBtns.forEach(btn => {
  btn.addEventListener('click', () => {
    langBtns.forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    state.language = btn.dataset.lang;

    if (pendingUpload) {
      // The upload/fetch is still extracting + generating the overview in
      // the old language — cancel it and restart right away in the new one
      // instead of waiting for that to finish first.
      if (pendingUpload.type === 'file') upload(pendingUpload.file);
      else uploadUrl(pendingUpload.url);
    } else if (state.contentId) {
      loadPage(state.currentIndex, true);
    }
  });
});

// Reflect the restored preference onto the buttons themselves — the HTML
// hardcodes "1" as active by default, which is wrong if a different choice
// was remembered from a previous visit.
pagesPerStepBtns.forEach(btn => {
  btn.classList.toggle('active', parseInt(btn.dataset.pages, 10) === state.pagesPerStep);
});

pagesPerStepBtns.forEach(btn => {
  btn.addEventListener('click', () => {
    pagesPerStepBtns.forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    state.pagesPerStep = parseInt(btn.dataset.pages, 10);
    try { localStorage.setItem('pagesPerStep', state.pagesPerStep); } catch { /* ignore */ }
    if (state.contentId) {
      updateNav();
      updateNearbyPages();
      loadPage(state.currentIndex, true);
    }
  });
});

reExplain.addEventListener('click', () => loadPage(state.currentIndex, true));
openDocumentBtn.addEventListener('click', () => {
  if (state.documentUrl) window.open(state.documentUrl, '_blank', 'noopener');
});
autoPlayBtn.addEventListener('click', () => {
  if (state.autoPlay) stopAutoPlay();
  else startAutoPlay();
});

// ── Navigation ────────────────────────────────────────────────────────────────
// Any manual navigation hands control back from auto-play — otherwise going
// Prev while auto-play is still running (nothing ever turned it off) loads
// the earlier page, reads it aloud since auto-play is still on, then
// auto-advances forward again the moment that finishes, undoing the Prev.
// Prev/Next move by a whole step (however many pages are currently bundled
// together), not just one page — getForwardStep/getBackwardStep figure out
// exactly where the current step ends/the previous one starts.
function goToNextStep() {
  const step = getForwardStep(state.currentIndex);
  goToPage(step[step.length - 1] + 1);
}
function goToPrevStep() {
  const prevStep = getBackwardStep(state.currentIndex - 1);
  goToPage(prevStep.length ? prevStep[0] : state.currentIndex - 1);
}

prevBtn.addEventListener('click',    () => { stopAutoPlay(); goToPrevStep(); });
nextBtn.addEventListener('click',    () => { stopAutoPlay(); goToNextStep(); });
prevBottom.addEventListener('click', () => { stopAutoPlay(); goToPrevStep(); });
nextBottom.addEventListener('click', () => { stopAutoPlay(); goToNextStep(); });

jumpBtn.addEventListener('click', () => {
  const target = parseInt(jumpInput.value);
  if (isNaN(target)) return;
  // Find the first readable page at or after the requested page number
  const found = state.pages.findIndex(p => p.page_num >= target);
  if (found !== -1) { stopAutoPlay(); goToPage(found); }
});
jumpInput.addEventListener('keydown', e => { if (e.key === 'Enter') jumpBtn.click(); });

document.addEventListener('keydown', e => {
  if (e.target.tagName === 'INPUT') return;
  if (e.key === 'ArrowRight' || e.key === 'ArrowDown') { stopAutoPlay(); goToNextStep(); }
  if (e.key === 'ArrowLeft'  || e.key === 'ArrowUp')   { stopAutoPlay(); goToPrevStep(); }
});

function goToPage(index) {
  if (!state.pages.length) return;
  index = Math.max(0, Math.min(index, state.pages.length - 1));
  state.currentIndex = index;

  stopAudio(); // stop any playing audio when navigating

  // Restore the best available summary for context when jumping around —
  // reset first so a page with no earlier cached summary (e.g. jumping
  // back before anything you've read) doesn't inherit stale, later context.
  state.summary    = '';
  state.nextTeaser = '';
  for (let i = index - 1; i >= 0; i--) {
    if (state.summaryCache[i]) { state.summary = state.summaryCache[i]; break; }
  }

  // Same idea for the glossary, but inclusive of this page itself — unlike
  // the "story so far" summary (which should describe only what came
  // before the page about to be shown), the glossary panel is a reference
  // the reader checks while ON a page, so revisiting an already-read page
  // should still show the terms it introduced, not just earlier ones.
  state.glossary = {};
  for (let i = index; i >= 0; i--) {
    if (state.glossaryCache[i]) { state.glossary = state.glossaryCache[i]; break; }
  }
  updateGlossaryPanel();

  updateNav();
  updateNearbyPages();
  loadPage(index, false);
  saveProgress(index);
}

// Remembers the current page so it can be resumed from any device. Fire-
// and-forget — failures are silently ignored, since this is a nice-to-have
// and should never interrupt reading.
function saveProgress(index) {
  if (!state.contentId) return;
  fetch('/progress', {
    method:  'POST',
    headers: { 'Content-Type': 'application/json' },
    body:    JSON.stringify({ content_id: state.contentId, page_index: index, glossary: state.glossary }),
  }).catch(() => {});
}

function updateNav() {
  const i     = state.currentIndex;
  const total = state.pages.length;
  const step  = getForwardStep(i);
  const p     = state.pages[i];
  const last  = state.pages[total - 1];
  const stepLast = state.pages[step[step.length - 1]];

  pageLabel.textContent = step.length > 1
    ? `Pages ${p.page_num}–${stepLast.page_num} of ${last.page_num}`
    : `Page ${p.page_num} of ${last.page_num}`;
  prevBtn.disabled    = i === 0;
  nextBtn.disabled    = step[step.length - 1] === total - 1;
  prevBottom.disabled = i === 0;
  nextBottom.disabled = step[step.length - 1] === total - 1;
}

function updateNearbyPages() {
  const i     = state.currentIndex;
  const step  = getForwardStep(i);
  const start = Math.max(0, i - 3);
  const end   = Math.min(state.pages.length - 1, i + 3);

  nearbyPages.innerHTML = '';
  for (let j = start; j <= end; j++) {
    const p  = state.pages[j];
    const el = document.createElement('div');
    el.className = 'page-item' + (step.includes(j) ? ' active' : '');

    const label = document.createElement('span');
    label.textContent = p.title;
    label.style.flex = '1';
    label.style.minWidth = '0';
    el.appendChild(label);
    el.addEventListener('click', () => { stopAutoPlay(); goToPage(j); closeSidebar(); });

    // Quick look at this page's explanation without actually navigating
    // there — your real spot and running summary stay exactly as they were.
    const peekBtn = document.createElement('button');
    peekBtn.className = 'page-peek-btn';
    peekBtn.title = 'Peek at this page without leaving where you are';
    peekBtn.textContent = '👁';
    peekBtn.onclick = e => { e.stopPropagation(); openPeek(j); };
    el.appendChild(peekBtn);

    nearbyPages.appendChild(el);
  }
}

// When several pages are shown together, the prompt asks Claude to put a
// short heading of exactly "Page <number>" on its own line before each
// page's section (see build_system_prompt's multi-page note). Find those
// headings in the rendered output and attach a peek icon to each one, so a
// specific page in the group can be read in isolation. Deliberately an
// exact full-text match (not just "starts with") — a paragraph that
// happens to start with "Page 12" but keeps going is real prose, not a
// heading, and shouldn't get a button glued onto it.
function addPeekIconsToHeadings(container, step) {
  if (step.length <= 1) return;
  container.querySelectorAll('*').forEach(el => {
    if (el.querySelector('*')) return; // only leaf elements can BE a heading
    if (el.classList.contains('inline-peek-btn')) return;
    const text = el.textContent.trim();
    const m = text.match(/^Pages?\s+(\d+)$/i);
    if (!m) return;
    const pageNum = parseInt(m[1], 10);
    const idx = state.pages.findIndex(p => p.page_num === pageNum);
    if (idx === -1 || !step.includes(idx)) return;

    const btn = document.createElement('button');
    btn.className = 'inline-peek-btn';
    btn.textContent = '👁';
    btn.title = 'Read just this page on its own';
    btn.onclick = e => { e.stopPropagation(); openPeek(idx); };
    el.appendChild(btn);
  });
}

let peekLoadToken = 0;

async function openPeek(index) {
  stopAudio(); // don't let peeked audio and the main page's audio overlap
  const myToken = ++peekLoadToken;
  const isCurrent = () => myToken === peekLoadToken;

  const p = state.pages[index];
  peekTitle.textContent = p.title;
  peekBody.innerHTML = `
    <div class="loading-wrap">
      <div class="loading-dots"><span></span><span></span><span></span></div>
    </div>`;
  peekReadBtn.hidden = true;
  peekOverlay.hidden = false;

  // The actual book text for just this one page — not another AI-generated
  // explanation (that's what "Read explanation" and "Read page text" are
  // already for on the main page). A peek is meant to be instant and free:
  // no AI call, straight to the real words, read aloud right away.
  try {
    const res = await fetch(`/page-text?content_id=${state.contentId}&page_index=${index}`);
    if (!isCurrent()) return;

    if (!res.ok) {
      peekBody.innerHTML = `<div class="error-box">Couldn't load that page (status ${res.status}).</div>`;
      return;
    }

    const data = await res.json();
    if (!isCurrent()) return;

    const div = document.createElement('div');
    div.className = 'explanation';
    div.textContent = data.text;
    peekBody.innerHTML = '';
    peekBody.appendChild(div);

    peekReadBtn.hidden = false;
    peekReadBtn.dataset.label = '🔊 Read aloud';
    peekReadBtn.textContent   = peekReadBtn.dataset.label;
    peekReadBtn.onclick = () => ttsPlay(peekReadBtn, data.text);

    // The shared word-highlight panel normally attaches itself next to the
    // main page's TTS bar — redirect it into the popup instead, so playing
    // audio from here doesn't leak that panel out into the page behind it.
    ttsPanelHost = peekBody;

    // Start reading it immediately — the whole point of a peek is to just
    // hear this page right away, not tap yet another button after opening it.
    ttsPlay(peekReadBtn, data.text);
  } catch {
    if (isCurrent()) peekBody.innerHTML = `<div class="error-box">Couldn't reach the server — check your connection and try again.</div>`;
  }
}

function closePeek() {
  peekLoadToken++; // invalidate any still-in-flight peek request
  stopAudio();
  peekOverlay.hidden = true;
  peekBody.innerHTML = '';
  ttsPanelHost = null; // restore normal main-page behavior for the next play
}

peekClose.addEventListener('click', closePeek);
peekOverlay.addEventListener('click', e => { if (e.target === peekOverlay) closePeek(); });

// Front-matter pages (copyright notice, ISBN, etc.) are skipped by Next/Prev,
// but listed here so they're easy to jump to and double-check by hand.
function updateSkippedPages() {
  const skipped = state.pages.filter(p => p.skip);
  if (!skipped.length) {
    skippedPages.hidden = true;
    skippedPages.innerHTML = '';
    return;
  }

  skippedPages.hidden = false;
  skippedPages.innerHTML = '';

  const label = document.createElement('div');
  label.className = 'skipped-pages-label';
  label.textContent = 'Skipped (front matter)';
  skippedPages.appendChild(label);

  skipped.forEach(p => {
    const el = document.createElement('div');
    el.className = 'skipped-page-item';
    el.textContent = p.title;
    el.addEventListener('click', () => { stopAutoPlay(); goToPage(p.index); closeSidebar(); });
    skippedPages.appendChild(el);
  });
}

// Invented names, terms, and concepts explained so far, so a reader on page
// 600 can be reminded what something from page 10 meant without re-reading.
function updateGlossaryPanel() {
  const terms = Object.keys(state.glossary);
  if (!terms.length) {
    glossaryPanel.hidden = true;
    glossaryPanel.innerHTML = '';
    return;
  }

  glossaryPanel.hidden = false;
  glossaryPanel.innerHTML = '';

  const label = document.createElement('div');
  label.className = 'glossary-label';
  label.textContent = 'Glossary';
  glossaryPanel.appendChild(label);

  terms.sort((a, b) => a.localeCompare(b)).forEach(term => {
    const el = document.createElement('div');
    el.className = 'glossary-item';
    const name = document.createElement('span');
    name.className = 'glossary-term';
    name.textContent = term;
    const def = document.createElement('span');
    def.className = 'glossary-def';
    def.textContent = state.glossary[term];
    el.appendChild(name);
    el.appendChild(def);
    glossaryPanel.appendChild(el);
  });
}

// ── Explanation ───────────────────────────────────────────────────────────────
// Navigating away mid-stream cancels the old request instead of blocking the
// new one — activeLoadToken marks which call is still "current" so a
// superseded call's late-arriving data never overwrites the new page's view.
let activeLoadToken = 0;
let activeAbortController = null;

async function loadPage(index, forceRefresh) {
  const step = getForwardStep(index);
  const key  = `${index}-${state.pagesPerStep}-${state.mode}-${state.language}`;

  // Whatever was previously loading is no longer wanted — cancel it so it
  // stops burning tokens and can't race with what we're about to show.
  if (activeAbortController) activeAbortController.abort();
  activeAbortController = null;
  const myToken = ++activeLoadToken;
  const isCurrent = () => myToken === activeLoadToken;

  if (!forceRefresh && state.cache[key]) {
    render(state.cache[key]);
    output.scrollTop = 0;
    return;
  }

  const controller = new AbortController();
  activeAbortController = controller;
  state.streaming = true;

  output.innerHTML = overviewHTML() + pageImagesHTML(step) + `
    <div class="loading-wrap">
      <div class="loading-dots"><span></span><span></span><span></span></div>
    </div>`;

  try {
    const res = await fetch('/explain', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({
        content_id:   state.contentId,
        page_indices: step,
        mode:         state.mode,
        summary:      state.summary,
        language:     state.language,
        glossary:     state.glossary,
        force_refresh: !!forceRefresh,
      }),
      signal: controller.signal,
    });
    if (!isCurrent()) return;

    if (!res.ok) {
      // err.detail is usually a plain string (our own error messages), but
      // FastAPI's automatic validation errors send it as a list of objects
      // instead — rendering that directly used to print a useless literal
      // "[object Object]" with zero information in it.
      let message = 'Something went wrong.';
      try {
        const err = await res.json();
        if (typeof err.detail === 'string' && err.detail) {
          message = err.detail;
        } else if (Array.isArray(err.detail) && err.detail.length) {
          message = err.detail.map(d => {
            if (!d) return JSON.stringify(d);
            const field = Array.isArray(d.loc) ? d.loc.slice(1).join('.') : '';
            return (field ? `${field}: ` : '') + (d.msg || JSON.stringify(d));
          }).join('; ');
        } else if (err.detail) {
          message = JSON.stringify(err.detail);
        }
      } catch { /* response wasn't JSON at all — keep the generic message */ }
      output.innerHTML = `<div class="error-box">${message} (status ${res.status})</div>`;
      if (state.autoPlay) advanceAutoPlay(); // don't silently stall on an unreadable page
      return;
    }

    const reader  = res.body.getReader();
    const decoder = new TextDecoder();
    let accumulated = '';

    const div = document.createElement('div');
    div.className = 'explanation';
    output.innerHTML = overviewHTML() + pageImagesHTML(step);
    output.appendChild(div);
    output.scrollTop = 0;

    while (true) {
      const { done, value } = await reader.read();
      if (!isCurrent()) { reader.cancel(); return; }
      if (done) break;
      for (const line of decoder.decode(value).split('\n')) {
        if (!line.startsWith('data: ')) continue;
        const payload = line.slice(6);
        if (payload === '[DONE]') break;
        try {
          const obj = JSON.parse(payload);
          if (obj.error) {
            div.innerHTML = `<div class="error-box">${obj.error}</div>`;
            if (state.autoPlay) advanceAutoPlay();
            return;
          }
          accumulated += obj.text;
          div.innerHTML = marked.parse(accumulated);
        } catch { /* ignore partial JSON */ }
      }
    }

    state.cache[key] = accumulated;

    // Captured before the peek icons go in below — .innerText would
    // otherwise include their 👁 label, which gets read aloud as the
    // literal word "eye" right in the middle of the explanation.
    const speechText = div.innerText;

    // When several pages are shown together, each gets its own "Page N"
    // heading — add a peek icon next to each one so a specific page can be
    // read in isolation instead of only ever reading the whole group.
    addPeekIconsToHeadings(div, step);

    // Add TTS buttons below the explanation
    addTTSBar(speechText);

    // Update the rolling summary in the background after the page is read
    updateSummary(index, step);
  } catch (err) {
    if (err.name === 'AbortError') return; // superseded by a newer page load
    output.innerHTML = `<div class="error-box">${err.message}</div>`;
    if (state.autoPlay && isCurrent()) advanceAutoPlay();
  } finally {
    if (isCurrent()) state.streaming = false;
  }
}

async function updateSummary(pageIndex, step) {
  step = step || getForwardStep(pageIndex);
  try {
    const res = await fetch('/summarize', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({
        content_id:      state.contentId,
        page_indices:    step,
        current_summary: state.summary,
        language:        state.language,
        glossary:        state.glossary,
      }),
    });
    if (res.ok) {
      const data = await res.json();
      state.summaryCache[pageIndex]  = data.summary;
      state.glossaryCache[pageIndex] = data.glossary || state.glossary;

      // Only touch the live "story so far" context if the user hasn't
      // already navigated elsewhere while this request was in flight —
      // otherwise a late response would overwrite the correct context
      // for whatever page they're actually looking at now.
      if (pageIndex === state.currentIndex) {
        state.summary    = data.summary;
        state.nextTeaser = data.next_teaser || '';
        state.glossary   = state.glossaryCache[pageIndex];
        const box = document.getElementById('context-box');
        if (box) box.outerHTML = overviewHTML();
        updateGlossaryPanel();
        saveProgress(pageIndex); // persist newly-learned glossary terms right away
      }
    }
  } catch { /* fail silently — summary is nice-to-have, not critical */ }
}

function render(markdown) {
  const div = document.createElement('div');
  div.className = 'explanation';
  div.innerHTML = marked.parse(markdown);
  output.innerHTML = overviewHTML() + pageImagesHTML(getForwardStep(state.currentIndex));
  output.appendChild(div);

  // Captured before the peek icons go in below — see the matching comment
  // in loadPage() for why this has to happen in this order.
  const speechText = div.innerText;
  addPeekIconsToHeadings(div, getForwardStep(state.currentIndex));
  addTTSBar(speechText);

  // A cache hit skips straight here instead of through loadPage()'s
  // streaming path, which is also where the summary update normally gets
  // triggered. Only re-summarize if this exact page hasn't been
  // summarized yet — a genuine revisit of an already-read page already
  // has it cached, so this is a no-op for the common case.
  if (!state.summaryCache[state.currentIndex]) {
    updateSummary(state.currentIndex, getForwardStep(state.currentIndex));
  }
}

function pageImageHTML(index) {
  if (!state.hasPageImages || !state.contentId) return '';
  const src = `/page-image?content_id=${state.contentId}&page_index=${index}`;
  return `<div class="page-image-wrap">
    <img class="page-image-img" src="${src}" alt="Page ${index + 1}"
         onclick="openPageImageLightbox('${src}')"
         onerror="this.style.display='none'; this.nextElementSibling.style.display='block'" />
    <p style="display:none;color:#888;text-align:center;padding:12px">⚠️ Page image could not be loaded</p>
  </div>`;
}

// Same as pageImageHTML, but for every page in a step — each page still
// gets its own image shown individually (not merged), so the zoom lightbox
// keeps working exactly like it did for a single page.
function pageImagesHTML(indices) {
  return indices.map(pageImageHTML).join('');
}

// Holds the cleanup for whichever lightbox is currently open, so Escape/close
// button/backdrop-click all tear down the same window-level drag listeners
// instead of just removing the DOM node and leaking them.
let closeLightbox = null;

function openPageImageLightbox(src) {
  closeLightbox?.();

  const overlay = document.createElement('div');
  overlay.id = 'page-image-lightbox';
  overlay.className = 'page-image-lightbox';

  const img = document.createElement('img');
  img.src = src;
  img.alt = 'Enlarged page';
  img.draggable = false;

  const closeBtn = document.createElement('button');
  closeBtn.className = 'lightbox-close';
  closeBtn.textContent = '✕';
  closeBtn.setAttribute('aria-label', 'Close');

  const zoomControls = document.createElement('div');
  zoomControls.className = 'lightbox-zoom-controls';
  const zoomOutBtn = document.createElement('button');
  zoomOutBtn.textContent = '−';
  zoomOutBtn.setAttribute('aria-label', 'Zoom out');
  const zoomLabel = document.createElement('span');
  zoomLabel.className = 'lightbox-zoom-label';
  const zoomInBtn = document.createElement('button');
  zoomInBtn.textContent = '+';
  zoomInBtn.setAttribute('aria-label', 'Zoom in');
  zoomControls.append(zoomOutBtn, zoomLabel, zoomInBtn);

  overlay.append(img, closeBtn, zoomControls);
  document.body.appendChild(overlay);

  const MIN_SCALE = 1, MAX_SCALE = 5, DBLCLICK_SCALE = 2.5;
  let scale = MIN_SCALE, originX = 0, originY = 0;
  let panning = false, panStartX = 0, panStartY = 0, originAtPanStartX = 0, originAtPanStartY = 0;
  let pinchStartDist = 0, pinchStartScale = 1;

  function clampOrigin() {
    // Keep the pan within the scaled image's bounds so it can't be dragged
    // fully off-screen with no way back.
    const maxX = (img.clientWidth  * (scale - 1)) / 2;
    const maxY = (img.clientHeight * (scale - 1)) / 2;
    originX = Math.min(maxX, Math.max(-maxX, originX));
    originY = Math.min(maxY, Math.max(-maxY, originY));
  }

  function render() {
    clampOrigin();
    img.style.transform = `translate(${originX}px, ${originY}px) scale(${scale})`;
    img.style.cursor = scale > MIN_SCALE ? 'grab' : 'zoom-in';
    zoomLabel.textContent = `${Math.round(scale * 100)}%`;
    zoomOutBtn.disabled = scale <= MIN_SCALE;
    zoomInBtn.disabled = scale >= MAX_SCALE;
  }

  function setScale(next) {
    scale = Math.min(MAX_SCALE, Math.max(MIN_SCALE, next));
    if (scale === MIN_SCALE) { originX = 0; originY = 0; }
    render();
  }

  zoomInBtn.onclick  = e => { e.stopPropagation(); setScale(scale + 0.5); };
  zoomOutBtn.onclick = e => { e.stopPropagation(); setScale(scale - 0.5); };

  img.addEventListener('wheel', e => {
    e.preventDefault();
    setScale(scale + (e.deltaY < 0 ? 0.25 : -0.25));
  }, { passive: false });

  img.addEventListener('dblclick', e => {
    e.stopPropagation();
    setScale(scale > MIN_SCALE ? MIN_SCALE : DBLCLICK_SCALE);
  });

  img.addEventListener('mousedown', e => {
    if (scale <= MIN_SCALE) return;
    e.preventDefault();
    panning = true;
    panStartX = e.clientX; panStartY = e.clientY;
    originAtPanStartX = originX; originAtPanStartY = originY;
    img.style.cursor = 'grabbing';
  });
  const onMouseMove = e => {
    if (!panning) return;
    originX = originAtPanStartX + (e.clientX - panStartX);
    originY = originAtPanStartY + (e.clientY - panStartY);
    render();
  };
  const onMouseUp = () => { panning = false; render(); };
  window.addEventListener('mousemove', onMouseMove);
  window.addEventListener('mouseup', onMouseUp);

  function touchDist(touches) {
    const [a, b] = touches;
    return Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
  }
  img.addEventListener('touchstart', e => {
    if (e.touches.length === 2) {
      pinchStartDist = touchDist(e.touches);
      pinchStartScale = scale;
    } else if (e.touches.length === 1 && scale > MIN_SCALE) {
      panning = true;
      panStartX = e.touches[0].clientX; panStartY = e.touches[0].clientY;
      originAtPanStartX = originX; originAtPanStartY = originY;
    }
  }, { passive: true });
  img.addEventListener('touchmove', e => {
    if (e.touches.length === 2 && pinchStartDist) {
      e.preventDefault();
      setScale(pinchStartScale * (touchDist(e.touches) / pinchStartDist));
    } else if (e.touches.length === 1 && panning) {
      e.preventDefault();
      originX = originAtPanStartX + (e.touches[0].clientX - panStartX);
      originY = originAtPanStartY + (e.touches[0].clientY - panStartY);
      render();
    }
  }, { passive: false });
  img.addEventListener('touchend', () => { panning = false; pinchStartDist = 0; render(); });

  const onKeydown = e => { if (e.key === 'Escape') closeLightbox?.(); };
  document.addEventListener('keydown', onKeydown);

  overlay.addEventListener('click', e => {
    if (e.target === overlay) closeLightbox?.();
  });
  closeBtn.addEventListener('click', () => closeLightbox?.());

  closeLightbox = () => {
    window.removeEventListener('mousemove', onMouseMove);
    window.removeEventListener('mouseup', onMouseUp);
    document.removeEventListener('keydown', onKeydown);
    overlay.remove();
    closeLightbox = null;
  };

  render();
}

function overviewHTML() {
  if (state.summary) {
    // Once the user has read pages, show where they are
    return `<div class="overview-box" id="context-box">
      <div class="overview-label-row">
        <span class="overview-label">Where you are</span>
        <button class="tts-btn overview-play-btn" id="overview-play-btn" data-label="🔊" title="Listen to this instead of reading it" onclick="playOverviewAloud(this)">🔊</button>
      </div>
      <div class="overview-summary">${marked.parse(state.summary)}</div>
    </div>`;
  }
  if (state.overview) {
    // Before reading anything, show the book overview
    return `<div class="overview-box" id="context-box">
      <div class="overview-label-row">
        <span class="overview-label">About this book</span>
        <button class="tts-btn overview-play-btn" id="overview-play-btn" data-label="🔊" title="Listen to this instead of reading it" onclick="playOverviewAloud(this)">🔊</button>
      </div>
      ${marked.parse(state.overview)}
    </div>`;
  }
  return '';
}

// Render's free tier puts the server to sleep after ~15 minutes with no
// traffic, so opening the app and then just sitting and reading for a while
// can land you back on a "waking up" screen mid-session. Pinging a cheap
// endpoint every few minutes keeps it awake for as long as this tab stays
// open and active — closing it (or a phone fully backgrounding it) stops
// the pings, same as if this code weren't here, but there's no time limit
// beyond that: a long reading session just keeps the server awake the
// whole time.
//
// On a phone, a locked screen freezes this tab's JavaScript completely —
// nothing a website does can ping anything once that happens. The Screen
// Wake Lock API asks the browser to hold off the *automatic* lock-from-
// inactivity for as long as this page is open and visible, which is enough
// to let the above keep going through a normal reading session. It can't
// (and shouldn't be able to) stop someone from pressing the physical lock
// button themselves, and it releases the moment this tab is backgrounded —
// re-requested below whenever the tab comes back to the front.
(function keepServerAwake() {
  const PING_EVERY_MS = 10 * 60 * 1000;   // comfortably under Render's ~15 min sleep timer
  let wakeLock = null;

  async function requestWakeLock() {
    if (!('wakeLock' in navigator)) return; // not supported on this browser — nothing more we can do
    try {
      wakeLock = await navigator.wakeLock.request('screen');
    } catch { /* refused (e.g. low battery mode) — the ping below still runs as long as the tab stays active */ }
  }
  requestWakeLock();

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') requestWakeLock();
  });

  setInterval(() => {
    fetch('/health').catch(() => {});
  }, PING_EVERY_MS);
})();

// ── Startup ──────────────────────────────────────────────────────────────────
// If a favorite book is set, skip the upload screen entirely and drop
// straight into it at the saved page — otherwise just show the library list
// (if any) alongside the normal upload options.
(async function bootstrapLibrary() {
  try {
    const res = await fetch('/library/favorite');
    if (res.ok) {
      const { content_hash } = await res.json();
      if (content_hash) {
        await openFromLibrary(content_hash);
        return; // openFromLibrary already calls loadLibrary() via initBook()
      }
    }
  } catch { /* fall through to just showing the library list */ }
  loadLibrary();
})();
