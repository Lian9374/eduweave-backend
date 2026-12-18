"""Validate the resolved Compose environment without printing configuration values."""

import argparse
import json
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="Require the demo workflow profile")
    args = parser.parse_args()
    services = json.load(sys.stdin)["services"]
    errors = []
    for name in ("api", "worker"):
        env = services[name]["environment"]
        for key in ("DATABASE_URL", "REDIS_URL", "S3_BUCKET", "S3_ENDPOINT_URL", "NEO4J_URL"):
            if not env.get(key):
                errors.append(f"{name}: {key} is required for this Compose stack")
        for component in ("EMBEDDING", "RAG", "AGENT"):
            keys = (f"{component}_MODEL", f"{component}_URL")
            if bool(env.get(keys[0])) != bool(env.get(keys[1])):
                errors.append(f"{name}: set both {keys[0]} and {keys[1]}, or leave both empty")
        if args.demo and str(env.get("WORKFLOW_DEMO_ENABLED")).lower() != "true":
            errors.append(f"{name}: supply --env-file .env.demo.example for the synthetic demo")
    if errors:
        parser.exit(2, "\n".join(errors) + "\n")
    print("Compose configuration verified")


if __name__ == "__main__":
    main()
