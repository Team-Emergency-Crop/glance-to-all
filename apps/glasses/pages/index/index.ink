<script def>
{
  "navigationBarTitleText": "GTA"
}
</script>

<script setup>
import { createCoreSession } from '../../lib/core-session.js';
import { createCoreAudioOutput } from '../../lib/core-audio-output.js';
import { createButtonSpeechInput } from '../../lib/button-speech-input.js';

var CORE_HOST = '192.168.0.4:8000';
var CORE_URL = 'ws://' + CORE_HOST + '/ws/session';

var session = null;
var output = null;
var input = null;
var generation = 0;
var prepared = false;
var busy = false;

function createUuid() {
  if (typeof crypto !== 'undefined' && crypto && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
    var r = Math.floor(Math.random() * 16);
    var v = c === 'x' ? r : ((r % 4) + 8);
    return v.toString(16);
  });
}

function stateName(s) {
  return s && s.state ? String(s.state) : 'none';
}

function shortText(text) {
  return String(text == null ? '' : text).slice(0, 60);
}

export default {
  data: {
    sessionState: 'idle',
    inputState: 'idle',
    outputState: 'idle',
    memo: ''
  },
  onLoad() {
    this.setup();
  },
  onShow() {
    this.setup();
  },
  onHide() {
    this.teardown();
  },
  onUnload() {
    this.teardown();
  },
  onKeyDown(event) {
    if (!event || event.code !== 'Enter') return;
    event.preventDefault();
    if (event.repeat) return;
    this.onTap();
  },
  setup() {
    if (session) return;
    var self = this;
    var gen = ++generation;
    prepared = false;
    busy = false;

    var localSession = null;
    var localOutput = createCoreAudioOutput({
      sendEvent: function (event, ref) { return localSession.sendEvent(event, ref); },
      onChange: function (s) {
        if (gen !== generation) return;
        self.setData({ outputState: stateName(s) });
      }
    });
    localSession = createCoreSession({
      url: CORE_URL,
      output: localOutput,
      onChange: function (s) {
        if (gen !== generation) return;
        self.setData({ sessionState: stateName(s) });
      },
      onTranscript: function (text) {
        if (gen !== generation) return;
        self.setData({ memo: shortText(text) });
      },
      onError: function (message) {
        if (gen !== generation) return;
        self.setData({ memo: shortText(message) });
      }
    });
    var localInput = createButtonSpeechInput({
      recorder: wx.media.getRecorderManager(),
      getConnection: localSession.getConnection,
      stopPlayback: localSession.beginUtterance,
      createUtteranceId: createUuid,
      onChange: function (s) {
        if (gen !== generation) return;
        localSession.observeInput(s);
        var patch = { inputState: stateName(s) };
        if (s && s.error) patch.memo = shortText(s.error);
        self.setData(patch);
      }
    });
    localSession.attachInput(localInput);

    session = localSession;
    output = localOutput;
    input = localInput;
    this.setData({ sessionState: 'idle', inputState: 'idle', outputState: 'idle', memo: '' });
    session.connect();
  },
  teardown() {
    generation++;
    var oldInput = input;
    var oldOutput = output;
    var oldSession = session;
    input = null;
    output = null;
    session = null;
    prepared = false;
    busy = false;
    if (oldInput) { try { oldInput.dispose(); } catch (e) {} }
    if (oldOutput) { try { oldOutput.dispose(); } catch (e) {} }
    if (oldSession) { try { oldSession.dispose(); } catch (e) {} }
  },
  async onTap() {
    if (!session || !input || !output || busy) return;
    var sessionState = session.snapshot().state;
    var inputState = input.snapshot().state;
    if (sessionState === 'error' || sessionState === 'idle') {
      session.connect();
      return;
    }
    if (inputState === 'starting' || inputState === 'recording') {
      input.submit();
      return;
    }
    if (inputState === 'idle' && sessionState === 'ready') {
      busy = true;
      try {
        if (!prepared) {
          prepared = await output.prepare();
          if (!prepared) {
            this.setData({ memo: 'audio not ready' });
            return;
          }
        }
        if (!input || !session) return;
        await input.start();
      } finally {
        busy = false;
      }
    }
  }
}
</script>

<page>
  <view class="container">
    <text class="title">session: {{ sessionState }}</text>
    <text class="sub">input: {{ inputState }}</text>
    <text class="sub">output: {{ outputState }}</text>
    <text class="sub">{{ memo }}</text>
  </view>
</page>

<style>
.container {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  height: 100vh;
}
.title {
  color: #40FF5E;
  width: 100%;
  text-align: center;
  font-size: 24px;
  line-height: 28px;
  margin-bottom: 12px;
}
.sub {
  color: #40FF5E;
  width: 100%;
  text-align: center;
  font-size: 15px;
  line-height: 20px;
}
</style>
