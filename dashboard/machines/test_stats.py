from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import shutil
import subprocess
import threading
import unittest
from unittest.mock import patch

import stats


class MachinesProtocolTest(unittest.TestCase):
    def test_serves_page_and_records_only_configured_remote_hosts(self):
        order = [('local', 'Local'), ('remote', 'Remote')]
        hosts = {key: stats.blank() for key, _ in order}
        with patch.multiple(stats, ORDER=order, hosts=hosts, LOCAL={'id': 'local'}):
            with ThreadingHTTPServer(('127.0.0.1', 0), stats.H) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=2)) as client:
                        client.request('GET', '/')
                        page = client.getresponse()
                        self.assertEqual(page.status, 200)
                        body = page.read()
                        self.assertEqual(body, stats.PAGE_PATH.read_bytes())
                        head = body.split(b"</head>", 1)[0]
                        for suffix, ctype in (("png", "image/png"), ("svg", "image/svg+xml")):
                            self.assertIn(f'href="/favicon.{suffix}"'.encode(), head)
                            client.request('GET', f'/favicon.{suffix}')
                            icon = client.getresponse()
                            self.assertEqual(icon.status, 200)
                            self.assertEqual(icon.getheader('Content-Type'), ctype)
                            self.assertEqual(icon.read(), (stats.PAGE_PATH.parents[1] / f'favicon.{suffix}').read_bytes())
                        for host in ('local', 'absent', 'remote'):
                            sample = {'id': host, 'now': {'cpu': 12, 'ram_used': 5, 'ram_total': 10}}
                            client.request('POST', '/push', json.dumps(sample))
                            push = client.getresponse()
                            self.assertEqual(push.status, 204)
                            push.read()
                        client.request('GET', '/api')
                        api = client.getresponse()
                        self.assertEqual(api.status, 200)
                        local, remote = json.loads(api.read())['hosts']
                finally:
                    server.shutdown()
                    thread.join()
        self.assertEqual((local['id'], local['name'], local['online']), ('local', 'Local', False))
        self.assertEqual((remote['id'], remote['name'], remote['online']), ('remote', 'Remote', True))
        self.assertEqual(remote['hist']['ram'], [50.0])

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_ssd_capacity_shows_real_values_and_hides_an_unknown_bar(self):
        page = stats.PAGE_PATH.read_text()
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        js = """
const document = {addEventListener() {}, body: {classList: {toggle() {}}},
  querySelectorAll() {return []}};
const localStorage = {getItem() {}, setItem() {}};
const addEventListener = () => {};
const requestAnimationFrame = () => {};
const setInterval = () => {};
const fetch = () => new Promise(() => {});
""" + script + """
const label = {};
const bar = {firstElementChild: {style: {}}};
const results = [];
for (const sample of [
  {ssd_used: 412e9, ssd_total: 991e9},
  {ssd_used: 245e9, ssd_total: 245e9},
  {ssd_used: 0, ssd_total: 245e9},
  {ssd_used: 0, ssd_total: 0},
  {}
]) {
  showStorage(label, bar, sample);
  results.push([label.textContent, bar.hidden ? null : parseFloat(bar.firstElementChild.style.width)]);
}
console.log(JSON.stringify(results));
"""
        result = subprocess.run(["node", "-"], input=js, text=True, capture_output=True, timeout=10, check=True)
        self.assertEqual(json.loads(result.stdout), [
            ["412 GB used · 579 GB free of 1 TB", 100 * 412 / 991],
            ["245 GB used · 0 GB free of 245 GB", 100],
            ["0 GB used · 245 GB free of 245 GB", 0],
            ["Capacity unavailable", None],
            ["Capacity unavailable", None],
        ])

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_overflow_row_shows_the_configured_runner_state_and_lights_busy_slots(self):
        page = stats.PAGE_PATH.read_text()
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        js = """
const el = () => ({hidden: false, dataset: {}, style: {}, textContent: "", innerHTML: "", children: [],
  setAttribute(k, v) {this[k] = v}});
const parts = {h2: el(), ".ov-state": el(), ".ov-note": el(), ".ov-jobs": el(), ".ov-bars": el()};
const box = Object.assign(el(), {querySelector: s => parts[s]});
const bars = parts[".ov-bars"];
Object.defineProperty(bars, "innerHTML", {set(v) {this.children = Array.from({length: v.split("<b>").length - 1}, () => ({style: {}}))}, get() {return ""}});
const document = {addEventListener() {}, body: {classList: {toggle() {}}}, querySelectorAll() {return []},
  getElementById: id => id === "overflow" ? box : null};
const localStorage = {getItem() {}, setItem() {}};
const addEventListener = () => {};
const requestAnimationFrame = () => {};
const setInterval = () => {};
const fetch = () => new Promise(() => {});
""" + script + """
const slots = Array(24).fill(0);
const seen = [];
const look = () => seen.push([box.hidden, box.dataset.state, parts.h2.textContent, parts[".ov-state"].textContent,
  parts[".ov-note"].textContent, parts[".ov-jobs"].innerHTML, bars.children.map(b => b.style.opacity).join(" ")]);
renderOverflow(undefined); seen.push([box.hidden]);
renderOverflow({name: "Outside1", state: "standby", jobs: 0, labels: [], why: null, slot_s: 300, slots}); look();
renderOverflow({name: "Outside1", state: "active", jobs: 2, labels: ["a<b", "lint"], why: null, slot_s: 300,
  slots: slots.slice(0, 22).concat([1, 2])}); look();
renderOverflow({name: "Outside1", state: "paused", jobs: 0, labels: [], why: "owner: budget", slot_s: 300, slots}); look();
const pausedLabel = bars["aria-label"];
renderOverflow({name: "Cloud overflow", state: "unconfigured", jobs: 0, labels: [], why: null, slot_s: 300, slots: []});
look(); seen[seen.length - 1].push(bars.hidden);
renderOverflow(null); seen.push([box.hidden]);
console.log(JSON.stringify([seen, pausedLabel]));
"""
        result = subprocess.run(["node", "-"], input=js, text=True, capture_output=True, timeout=10, check=True)
        seen, label = json.loads(result.stdout)
        dim = " ".join(["0.16"] * 24)
        self.assertEqual(seen, [
            [True],
            [False, "standby", "Outside1", "standby", "optional · 0 jobs · starts only when every local box is full", "", dim],
            [False, "active", "Outside1", "active", "2 running · overflow active",
             '<span title="a&lt;b">a&lt;b</span><span title="lint">lint</span>', " ".join(["0.16"] * 22 + ["0.58", "1.00"])],
            [False, "paused", "Outside1", "paused", "closed · owner: budget", "", dim],
            [False, "unconfigured", "Cloud overflow", "not set up",
             "optional · connect an outside runner to spill over when local boxes are full", "", "", True],
            [True],
        ])
        self.assertEqual(label, "Most Outside1 jobs per 5 minutes, last 2h 0m: " + ", ".join(["0"] * 24))
        self.assertIn(".overflow[hidden],.ov-bars[hidden]{display:none}", page)
