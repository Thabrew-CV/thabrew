"""Hit /v2 and confirm the LLM-today card uses the real daily budget."""
import re
import urllib.request

with urllib.request.urlopen("http://127.0.0.1:8080/v2", timeout=5) as r:
    html = r.read().decode("utf-8")

# Find the LLM today readout: looks like "$0.7345 / $10.00"
m = re.search(r"LLM today.*?\$([\d.]+)\s*/\s*\$([\d.]+)", html, re.S)
if m:
    spent = float(m.group(1))
    budget = float(m.group(2))
    print(f"  LLM today card: ${spent:.4f} / ${budget:.2f}")
    print(f"  status: {'OK — real $10 budget' if abs(budget - 10.0) < 0.01 else f'WRONG budget value {budget}'}")
else:
    print("  could not find LLM-today line")

# Confirm globe equity is real
m = re.search(r'class="globe-equity[^"]*">\$([\d.]+)', html)
print(f"  globe equity: ${m.group(1) if m else 'not-found'}")

# Confirm no orange/live theme attr
if 'class="dark" data-theme="live"' in html:
    print("  theme: live (orange)  WRONG")
elif 'class="dark">' in html:
    print("  theme: cyan default   OK")
