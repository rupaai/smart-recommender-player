// The film never waits for a subtitle file (static/nl/player-core.js, fetchSubtitle). Jellyfin can take minutes to pull
// a subtitle out of a big file; a browser holds the video back while a shown <track> loads, which looked like the film
// rewinding every 2 seconds. So a track gets no src and stays off until our own fetch has the file.
//   node tests/js/nl_subtitle_wait_check.js   (tests/test_nl_subtitles.py calls it when node exists)
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

let failed = 0;
function check(label, ok, detail) {
  if (ok) { console.log("  ok  " + label); } else { failed += 1; console.log("  FAIL " + label + (detail !== undefined ? " -> " + JSON.stringify(detail) : "")); }
}

function setup() {
  let now = 0, timers = [];
  const asked = [], tracks = [], events = [];
  const el = () => ({ src: "", track: { mode: "disabled", cues: [] }, addEventListener() {}, setAttribute() {} });
  const video = {
    textTracks: { addEventListener() {} }, addEventListener() {}, removeEventListener() {}, removeAttribute() {}, load() {},
    appendChild(t) { tracks.push(t); }
  };
  const win = {
    document: { createElement: el, addEventListener() {}, removeEventListener() {}, head: { appendChild() {} } },
    fetch: (url) => new Promise((resolve, reject) => asked.push({ url, reply: (status) => resolve({ ok: status < 400, status, blob: async () => "WEBVTT" }), drop: () => reject(new Error("offline")) })),
    URL: { createObjectURL: () => "blob:1", revokeObjectURL() {} }, Blob: class {},
    setTimeout: (fn, ms) => { timers.push({ at: now + ms, fn }); }, clearTimeout() {}, console, Date: { now: () => now }, Promise, Error
  };
  win.window = win;
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../../static/nl/player-core.js"), "utf8"), win);
  const player = win.NLPlayerCore.create(video);
  ["subtitlewait", "subtitlefailed"].forEach((n) => player.on(n, () => events.push(n)));
  player.setTextTracks([{ id: 3, label: "English", url: "/en.vtt" }, { id: 4, label: "Spanish", url: "/es.vtt" }]);
  const settle = () => new Promise((r) => setImmediate(r));
  return {
    player, asked, tracks, events, settle,
    async pass(ms) {
      now += ms;
      const due = timers.filter((t) => t.at <= now);
      timers = timers.filter((t) => t.at > now);
      due.forEach((t) => t.fn());
      await settle();
    }
  };
}

(async function () {
  let s = setup();
  check("no subtitle chosen: nothing is fetched", s.asked.length === 0 && s.tracks.every((t) => !t.src));

  s.player.showTextTrack(3);
  check("chosen: our own fetch asks for that one file", s.asked.length === 1 && s.asked[0].url === "/en.vtt", s.asked);
  check("while it loads the browser has nothing to wait for", !s.tracks[0].src && s.tracks[0].track.mode === "disabled", s.tracks[0]);
  await s.pass(3000);
  check("the page is told it is still loading", s.events.join() === "subtitlewait", s.events);
  s.asked[0].reply(502);
  await s.settle();
  check("a 502 (Jellyfin still busy) does not attach or give up", !s.tracks[0].src && s.events.length === 1, s.events);
  await s.pass(5000);
  check("it asks again", s.asked.length === 2, s.asked.length);
  s.asked[1].reply(200);
  await s.settle();
  check("it is shown when it arrives", s.tracks[0].src === "blob:1" && s.tracks[0].track.mode === "showing", s.tracks[0]);
  s.player.showTextTrack(null);
  s.player.showTextTrack(3);
  check("off and on again: no new fetch", s.asked.length === 2 && s.tracks[0].track.mode === "showing");

  s = setup();
  s.player.showTextTrack(3);
  s.player.showTextTrack(4);
  s.asked[0].reply(200);
  await s.settle();
  check("a file that arrives after another was chosen stays off", s.tracks[0].track.mode === "disabled" && !s.tracks[0].src);
  s.asked[1].reply(200);
  await s.settle();
  check("the chosen one shows", s.tracks[1].track.mode === "showing");

  s = setup();
  s.player.showTextTrack(3);
  s.asked[0].reply(404);
  await s.settle();
  check("a 404 is final", s.events.join() === "subtitlefailed", s.events);

  s = setup();
  s.player.showTextTrack(3);
  s.asked[0].drop();
  await s.settle();
  s.player.showTextTrack(null);
  await s.pass(5000);
  check("switched off: it stops asking", s.asked.length === 1 && s.events.length === 0, s.events);

  s = setup();
  s.player.showTextTrack(3);
  s.player.destroy();
  s.asked[0].reply(200);
  await s.settle();
  check("leaving the player: a late file is dropped", !s.tracks[0].src);

  process.exit(failed ? 1 : 0);
})();
