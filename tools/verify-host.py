"""验证 Host 头校验（DNS rebinding 防护）。"""
import json
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:7712"
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(path, body, host=None):
    headers = {"Content-Type": "application/json"}
    if host is not None:
        headers["Host"] = host
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), headers=headers)
    try:
        with op.open(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return -1


CASES = [
    ("正常（默认 Host）", "/api/cancel", {}, None),
    ("Host: 127.0.0.1:7712", "/api/cancel", {}, "127.0.0.1:7712"),
    ("Host: localhost:7712", "/api/cancel", {}, "localhost:7712"),
    ("Host: evil.com（rebinding）", "/api/cancel", {}, "evil.com"),
    ("Host: evil.com:7712", "/api/cancel", {}, "evil.com:7712"),
    ("Host: 192.168.1.5", "/api/cancel", {}, "192.168.1.5:7712"),
    ("Host: attacker.test", "/api/fetch", {}, "attacker.test"),
]

print("%-30s %-8s %s" % ("用例", "状态码", "结果"))
print("-" * 66)
ok = 0
for label, path, body, host in CASES:
    code = post(path, body, host)
    should_block = "evil" in label or "attacker" in label or "192.168" in label
    good = (code == 403) if should_block else (code not in (403,))
    ok += 1 if good else 0
    print("%-30s %-8s %s %s" % (label, code, "✅" if good else "❌",
                                "应拒" if should_block else "应放行"))
print()
print("通过 %d / %d" % (ok, len(CASES)))
