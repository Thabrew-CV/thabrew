"""Forensic audit: query each dashboard, extract globe equity, and trace.

Cross-tabs port (live=8080 / paper=8081) by view mode (paper / live) so we
can see exactly what the user is seeing.
"""
import re
import sys
import urllib.request

PATTERN = re.compile(r'<div class="globe-equity[^"]*">\$([\d,.]+)</div>')
SUB_PATTERN = re.compile(r'<div class="globe-equity-sub[^"]*">([^<]+)</div>')


def fetch(port: int, mode: str) -> tuple[str, str]:
    url = f"http://127.0.0.1:{port}/v2?mode={mode}"
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            html = r.read().decode("utf-8")
    except Exception as e:
        return ("ERROR", str(e))
    m = PATTERN.search(html)
    sub = SUB_PATTERN.search(html)
    eq = m.group(1) if m else "not-found"
    sub_text = sub.group(1).strip()[:60] if sub else "n/a"
    return (eq, sub_text)


def main() -> None:
    print("port  mode    globe-equity      sub-line")
    print("----  ------  ----------------  --------")
    for port in (8080, 8081):
        for mode in ("paper", "live"):
            eq, sub = fetch(port, mode)
            print(f"{port}  {mode:6}  ${eq:14}  {sub}")
    print()
    print("Expected:")
    print("  - 8080 (live DB) mode=live should show $56  (orange theme)")
    print("  - 8081 (paper DB) mode=paper should show $1000 (cyan theme)")


if __name__ == "__main__":
    main()
