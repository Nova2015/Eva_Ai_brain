"""
EVA grounded चाचणी: कवितेचा खरा chunk context म्हणून देऊन model किती बरोबर उत्तर देतो.
(retrieval वगळून फक्त LLM ची तपासणी.)

चालवा (eva-ml-service फोल्डरमधून):
    $env:EVA_LOCAL_ONLY="1"
    $env:OLLAMA_MODEL="eva-gemma4b"
    python eva_grounded_test.py "D:\\path\\1001030024_clean.txt"
"""
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
try:
    from dotenv import load_dotenv, find_dotenv
    load_dotenv(find_dotenv(usecwd=True))
except Exception:
    pass

import model_router as m

if len(sys.argv) < 2:
    sys.exit("Usage: python eva_grounded_test.py <1001030024_clean.txt>")

text = open(sys.argv[1], encoding="utf-8-sig", errors="replace").read()
i = text.find("पाडगावकर")
if i < 0:
    sys.exit("'पाडगावकर' फाइलमध्ये सापडले नाही")
chunk = text[max(0, i - 400): i + 900]
context = f"[Source 1: 1001030024_clean.txt]\n{chunk}"
print("--- context (पहिले 300 अक्षरे) ---\n", chunk[:300], "\n")

QUESTIONS = [
    "जय जय हे भारत देशा ही कविता कोणी लिहिली?",
    "या कवितेत कोणता भाव व्यक्त झाला आहे?",
    "jay jay he bharat desha kavita konachi ahe?",
]
SYSTEM = m.EVA_SYSTEM + m.language_directive("mr")
for q in QUESTIONS:
    t0 = time.time()
    r = m.route_and_call(q, context=context, system=SYSTEM)
    print(f"प्रश्न: {q}\n  provider={r['provider']} model={r['model']} वेळ={time.time()-t0:.1f}s\n  उत्तर: {r['answer']}\n")
