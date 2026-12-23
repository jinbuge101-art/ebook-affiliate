"""Supplemental smoke test of the generated gate JS with an in-memory DOM."""
import json
import re
import secrets
import shutil
import subprocess
import unittest

import commercialize
import ebook_orders


class LegacyReaderTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "optional local JS runtime unavailable")
    def test_original_gate_submit(self):
        secret = secrets.token_urlsafe()
        buyer, book = "测试读者", "测试书"
        expected = commercialize.make_activation(buyer, book, secret)
        delivered = ebook_orders.make_activation(buyer, book, secret)
        html = commercialize.inject_gate(
            "<html><body><p>sample</p></body></html>", expected,
            book, [], "", buyer=buyer, secret=secret,
        )
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
        gate_js, = [x for x in scripts if "__gate" in x]
        harness = """
        const window = {};
        const classes = new Set();
        const nodes = {
          __act: {focus(){}}, __actBtn: {}, __gateMsg: {},
          __gate: {setAttribute(){}},
          __gateForm: {addEventListener(name, handler){ this[name] = handler; }}
        };
        const document = {
          readyState: "complete",
          getElementById(id){ return nodes[id]; },
          documentElement: {classList: {
            add(c){ classes.add(c); }, remove(c){ classes.delete(c); }
          }}
        };
        """
        submit = """
        function submit(code) {
          nodes.__act.value = code;
          nodes.__gateForm.submit({preventDefault(){}});
        }
        if (!classes.has('__ebook-gated') || nodes.__gate.hidden) process.exit(2);
        submit(%s);
        if (!classes.has('__ebook-gated') || nodes.__gate.hidden) process.exit(3);
        submit(%s);
        if (classes.has('__ebook-gated') || !nodes.__gate.hidden) process.exit(4);
        """ % (json.dumps(secrets.token_hex(8)), json.dumps(delivered))
        # Pipe the synthetic gate to stdin. Do not expose codes in argv or logs.
        result = subprocess.run(["node", "-"], input=harness + gate_js + submit,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
