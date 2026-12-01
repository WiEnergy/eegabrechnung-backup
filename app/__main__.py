"""Kommandozeile:  python -m app serve | backup | replicate | website | checks | check-config"""
import logging
import os
import sys


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    if cmd == "serve":
        import uvicorn
        uvicorn.run("app.web:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8080")),
                    proxy_headers=True, log_level="warning")
    elif cmd in ("backup", "replicate", "website", "checks"):
        from .runner import run_sync
        run = run_sync({"backup": "backup", "replicate": "replication", "website": "website", "checks": "checks"}[cmd])
        sys.exit(0 if run and run.status != "failed" else 1)
    elif cmd == "check-config":
        from .config import load_config
        cfg = load_config()
        print("Konfiguration ok:", ", ".join(cfg.instances))
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
