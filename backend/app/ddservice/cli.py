import argparse
import asyncio
import json
from pathlib import Path
from .config import load
from .clients import Clients
from .parsers import Parser, capabilities
from .business import classify_hint, extract


async def run(args):
    settings = load(args.config)
    if args.doctor:
        print(json.dumps(capabilities(settings), ensure_ascii=False, indent=2)); return
    if not args.file:
        raise SystemExit("--file is required")
    clients = Clients(settings)
    try:
        doc = await Parser(settings, clients).parse(args.file.resolve(), engine=args.engine)
        result = {"parsed": doc.to_dict(), "classification": classify_hint(args.file.name)}
        if args.type_id:
            result["extraction"] = await extract(doc, args.type_id, clients)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        print(json.dumps({"status": doc.status, "pages": doc.expected_pages, "processed_pages": len(doc.processed_pages),
                          "failed_pages": doc.failed_pages, "blocks": len(doc.blocks), "elapsed_ms": doc.elapsed_ms,
                          "output": str(args.output.resolve())}, ensure_ascii=False))
    finally:
        await clients.close()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--config", type=Path)
    p.add_argument("--doctor", action="store_true")
    p.add_argument("--file", type=Path)
    p.add_argument("--engine", choices=["auto", "native", "ocr", "mineru"], default="auto")
    p.add_argument("--type-id")
    p.add_argument("--output", type=Path, default=Path("business_data/result.json"))
    asyncio.run(run(p.parse_args()))

if __name__ == "__main__":
    main()
