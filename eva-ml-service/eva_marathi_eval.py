"""
EVA मराठी मूल्यमापन: 8 प्रश्न route_and_call मधून, मराठी निर्देशासह.
प्रत्येक उत्तरासाठी provider, model आणि वेळ (सेकंद) दाखवतो; निकाल marathi_eval_out.txt मध्ये (UTF-8) साठवतो.

चालवा (eva-ml-service फोल्डरमधून):
    $env:EVA_LOCAL_ONLY="1"      # cloud बंद, फक्त local
    python eva_marathi_eval.py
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

PROMPTS = [
    "hi eva kashi ahes?",
    "tu kon ahes?",
    "tu mla marathi madhye bol ki",
    "मला पुण्याचा ३ दिवसांचा प्रवास सुचव.",
    "भारताच्या स्वातंत्र्याबद्दल ५ ओळी लिही.",
    "Python मध्ये list आणि tuple मधला फरक सांग.",
    "mala ek sopi pohyachi recipe sang",
    "जय जय हे भारत देशा ही कविता कोणी लिहिली?",
]

SYSTEM = m.EVA_SYSTEM + m.language_directive("mr")
lines = []
for i, q in enumerate(PROMPTS, 1):
    t0 = time.time()
    r = m.route_and_call(q, system=SYSTEM)
    dt = time.time() - t0
    block = (
        f"[{i}] प्रश्न: {q}\n"
        f"    provider={r['provider']} model={r['model']} वेळ={dt:.1f}s\n"
        f"    उत्तर: {r['answer']}\n"
    )
    print(block)
    lines.append(block)

with open("marathi_eval_out.txt", "w", encoding="utf-8") as f:
    f.write("\n".join(lines))
print("साठवले: marathi_eval_out.txt")
