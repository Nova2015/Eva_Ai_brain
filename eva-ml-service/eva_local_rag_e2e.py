"""
EVA local RAG end-to-end चाचणी (retrieval + generation), काहीही साठवत नाही:
 - Chroma DB ची temp copy वाचतो, workspace 'default' चे chunks घेतो
 - multilingual embedding (paraphrase-multilingual-MiniLM-L12-v2) मेमरीमध्ये बनवतो
 - top-4 chunks context म्हणून local model ला देतो

.venv311 सक्रिय असताना चालवा (त्यातच torch + sentence-transformers आहेत):
    cd D:\\Eva_Ai_brain\\eva-ml-service
    $env:EVA_LOCAL_ONLY="1"
    $env:OLLAMA_MODEL="eva-gemma4b"
    $env:EVA_LOCAL_A_MODEL="eva-gemma4b"
    python eva_local_rag_e2e.py
"""
import os
os.environ["USE_TF"] = "0"
os.environ["USE_TORCH"] = "1"

import shutil
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
try:
    from dotenv import load_dotenv, find_dotenv
    load_dotenv(find_dotenv(usecwd=True))
except Exception:
    pass

import chromadb
from chromadb.config import Settings
from sentence_transformers import SentenceTransformer
import model_router as m

DB = Path(sys.argv[1] if len(sys.argv) > 1 else r"D:\Eva_Ai_brain\src\rag\data\chroma_db")
WORKSPACE = "default"
TOP_K = 4
EMBED = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

QUESTIONS = [
    "जय जय हे भारत देशा ही कविता कोणी लिहिली?",
    "jay jay he bharat desha kavita konachi ahe?",
    "जय जय हे भारत देशा या गीताचा विषय काय आहे?",
    "भारताची राजधानी कोणती?",   # पुस्तकात उत्तर नाही: अप्रासंगिक context वर model कसा वागतो
]


def main():
    tmp = Path(tempfile.mkdtemp(prefix="evae2e_"))
    try:
        work = tmp / "db"
        shutil.copytree(DB, work)
        col = chromadb.PersistentClient(path=str(work), settings=Settings(anonymized_telemetry=False)).get_collection("eva_knowledge")
        got = col.get(where={"workspace_id": WORKSPACE}, include=["documents", "metadatas"])
        docs = [t or "" for t in got["documents"]]
        srcs = [(mm or {}).get("source", "?") for mm in got["metadatas"]]
        print(f"workspace '{WORKSPACE}': {len(docs)} chunks")

        emb = SentenceTransformer(EMBED)
        t0 = time.time()
        D = emb.encode(docs, batch_size=16, show_progress_bar=False, normalize_embeddings=True)
        print(f"chunks embed: {time.time()-t0:.1f}s\n")

        system = m.EVA_SYSTEM + m.language_directive("mr")
        out = []
        for q in QUESTIONS:
            t1 = time.time()
            qv = emb.encode([q], normalize_embeddings=True)[0]
            sims = D @ qv
            top = np.argsort(-sims)[:TOP_K]
            ctx = "\n\n".join(f"[Source {n}: {srcs[i]}]\n{docs[i]}" for n, i in enumerate(top, 1))
            t_ret = time.time() - t1
            r = m.route_and_call(q, context=ctx, system=system)
            total = time.time() - t1
            block = [f"प्रश्न: {q}", f"  retrieval={t_ret:.1f}s, एकूण={total:.1f}s, provider={r['provider']} model={r['model']}"]
            for n, i in enumerate(top, 1):
                block.append(f"  [Source {n}] {sims[i]:.3f}  {docs[i].replace(chr(10), ' ')[:90]}")
            block.append(f"  उत्तर: {r['answer']}\n")
            print("\n".join(block))
            out.append("\n".join(block))
        Path("e2e_out.txt").write_text("\n".join(out), encoding="utf-8")
        print("साठवले: e2e_out.txt")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
