<script def>
{
  "navigationBarTitleText": "GTA"
}
</script>

<script setup>
var CORE_URL = 'ws://192.168.0.4:8000/ws/session';

var socket = null;

export default {
  data: {
    status: 'Starting...',
    detail: '',
    count: 0
  },
  onLoad() {
    this.connect();
  },
  onHide() {
    this.close();
  },
  onUnload() {
    this.close();
  },
  onKeyDown(event) {
    // 탭(Enter)하면 다시 연결
    if (event.code === 'Enter') {
      event.preventDefault();
      this.connect();
    }
  },
  close() {
    if (socket) {
      var s = socket;
      socket = null;
      try { s.close(); } catch (e) {}
    }
  },
  connect() {
    var self = this;
    this.close();
    this.setData({ status: 'Connecting...', detail: CORE_URL, count: 0 });
    var ws = new WebSocket(CORE_URL);
    socket = ws;
    ws.onopen = function () {
      if (socket !== ws) return;
      self.setData({ status: 'Waiting session...' });
    };
    ws.onmessage = function (e) {
      if (socket !== ws) return;
      if (typeof e.data !== 'string') return;
      var msg = null;
      try { msg = JSON.parse(e.data); } catch (err) { return; }
      var n = self.data.count + 1;
      if (msg && msg.type === 'session.created') {
        var id = msg.session_id || msg.sessionId || '';
        self.setData({ status: 'Connected', detail: String(id).slice(0, 8), count: n });
      } else {
        self.setData({ count: n });
      }
    };
    ws.onerror = function () {
      if (socket !== ws) return;
      self.setData({ status: 'Error', detail: 'tap to retry' });
    };
    ws.onclose = function () {
      if (socket !== ws) return;
      self.setData({ status: 'Closed', detail: 'tap to retry' });
    };
  }
}
</script>

<page>
  <view class="container">
    <text class="title">{{ status }}</text>
    <text class="sub">{{ detail }}</text>
    <text class="sub">msgs: {{ count }}</text>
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