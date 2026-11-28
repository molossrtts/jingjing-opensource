"""验证 CSRF 防护：伪造跨域 Origin 的 POST 应当被拒，同源/无 Origin 应放行。

⚠️ 只测会被拒的那几条 + 一条无害的放行，不真改配置、不真拉起程序。
"""
import json
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:7712"
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(path, body, origin=None, ctype="application/json"):
    headers = {"Content-Type": ctype}
    if origin is not None:
        headers["Origin"] = origin
    data = json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, headers=headers)
    try:
        with op.open(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw
    except Exception as e:
        return -1, str(e)


CASES = [
    ("恶意站跨域（text/plain）", "/api/fetch", {}, "http://evil.example.com", "text/plain"),
    ("恶意站跨域（json）", "/api/open", {"path": "C:\\Windows\\notepad.exe"},
     "https://attacker.test", "application/json"),
    ("空 Origin 头", "/api/cancel", {}, "", "application/json"),
    ("本机同源", "/api/cancel", {}, "http://127.0.0.1:7712", "application/json"),
    ("localhost", "/api/cancel", {}, "http://localhost:7712", "application/json"),
    ("无 Origin（已取消的写操作）", "/api/cancel", {}, None, "application/json"),
]

print("%-30s %-8s %s" % ("用例", "状态码", "结果"))
print("-" * 78)
blocked = 0
for label, path, body, origin, ctype in CASES:
    code, resp = post(path, body, origin, ctype)
    is_block = (code == 403)
    if "恶意站" in label:
        ok = is_block
        want = "应拒"
    else:
        ok = not is_block
        want = "应放行"
    if ok:
        blocked += 1
    msg = resp.get("error") if isinstance(resp, dict) else str(resp)[:50]
    print("%-30s %-8s %s %s  %s"
          % (label, code, "✅" if ok else "❌", want, (msg or "")[:36]))

print()
print("通过 %d / %d" % (blocked, len(CASES)))
