# bench/eval.py
import json, asyncio, httpx, os

API_URL = os.environ.get("HIVEMIND_API", "http://localhost:8000")

async def call_query(session, q):
    r = await session.post(API_URL + "/query", json={"id": q["id"], "query": q["query"]}, timeout=60.0)
    return await r.json()

async def main():
    with open("bench/bench_queries.json") as f:
        queries = json.load(f)
    async with httpx.AsyncClient() as client:
        tasks = [call_query(client, q) for q in queries]
        res = await asyncio.gather(*tasks)
    out = {"results": res}
    with open("bench/results.json", "w") as f:
        json.dump(out, f, indent=2)
    print("Wrote bench/results.json")

if __name__ == "__main__":
    asyncio.run(main())
