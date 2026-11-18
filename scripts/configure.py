"""Write config.toml to SSM Parameter Store, or rebuild it from there.

    python scripts/configure.py push [--config config.toml] [--profile P] [--dry-run]
    python scripts/configure.py pull [--config config.toml] [--profile P]

Two kinds of parameter come out of one file:

* `/<prefix>/data-feeds/kms-key-arn` and `/<prefix>/data-feeds/topic-arn` —
  resolved by CloudFormation at deploy time, because IAM policies and the SNS
  subscription need them before any code runs.
* `/<prefix>/config` — everything else, as one JSON document the Lambdas read at
  cold start through `shared/python/settings.py`. Keys are `<section>_<name>`,
  which is the lowercase form of the environment variable the code reads.

Tokens are not handled here. They go to Secrets Manager by hand (docs/setup.md),
so this script and its dry run can print everything they touch.
"""

import argparse
import json
import sys
import tomllib
from pathlib import Path

import boto3

DEPLOY_TIME = {
    ("data_feeds", "kms_key_arn"): "data-feeds/kms-key-arn",
    ("data_feeds", "topic_arn"): "data-feeds/topic-arn",
}

RUNTIME_SECTIONS = ("slack", "hubspot", "invoice")

REQUIRED = (("data_feeds", "kms_key_arn"), ("data_feeds", "topic_arn"), ("slack", "channel"))


def parameters(config):
    """`{name: value}` for every SSM parameter the file describes."""
    prefix = "/" + config["project_prefix"].strip("/")
    missing = [f"{section}.{key}" for section, key in REQUIRED if not config.get(section, {}).get(key)]
    if missing:
        sys.exit(f"config is missing required values: {', '.join(missing)}")
    result = {f"{prefix}/{name}": config[section][key] for (section, key), name in DEPLOY_TIME.items()}
    document = {
        f"{section}_{key}": value
        for section in RUNTIME_SECTIONS
        for key, value in config.get(section, {}).items()
    }
    if not document.get("invoice_supplier"):
        print("note: invoice.supplier is empty, so no sales invoices will be raised")
    result[f"{prefix}/config"] = json.dumps(document, ensure_ascii=False, sort_keys=True)
    return result


def push(ssm, config, dry_run):
    for name, value in parameters(config).items():
        current = None
        try:
            current = ssm.get_parameter(Name=name)["Parameter"]["Value"]
        except ssm.exceptions.ParameterNotFound:
            pass
        if current == value:
            print(f"unchanged  {name}")
            continue
        print(f"{'would set' if dry_run else 'set'}  {name} = {value}")
        if not dry_run:
            ssm.put_parameter(Name=name, Value=value, Type="String", Overwrite=True)


def toml_value(value):
    if isinstance(value, list):
        if not value:
            return "[]"
        return "[\n" + "".join(f"  {toml_value(item)},\n" for item in value) + "]"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def pull(ssm, prefix, region):
    prefix = "/" + prefix.strip("/")
    sections = {"data_feeds": {}}
    for (section, key), name in DEPLOY_TIME.items():
        sections[section][key] = ssm.get_parameter(Name=f"{prefix}/{name}")["Parameter"]["Value"]
    document = json.loads(ssm.get_parameter(Name=f"{prefix}/config")["Parameter"]["Value"])
    for flat, value in sorted(document.items()):
        section, _, key = flat.partition("_")
        sections.setdefault(section, {})[key] = value
    out = [f"project_prefix = {toml_value(prefix.strip('/'))}", f"region = {toml_value(region)}"]
    for section in ("data_feeds", *RUNTIME_SECTIONS):
        out.append(f"\n[{section}]")
        out.extend(f"{key} = {toml_value(value)}" for key, value in sections.get(section, {}).items())
    return "\n".join(out) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("push", "pull"))
    parser.add_argument("--config", default="config.toml", type=Path)
    parser.add_argument("--profile", default=None)
    parser.add_argument("--prefix", help="pull only: project prefix, when there is no config file yet")
    parser.add_argument("--region", default=None)
    parser.add_argument("--dry-run", action="store_true", help="push only: show what would change")
    args = parser.parse_args()

    if args.command == "push":
        config = tomllib.loads(args.config.read_text())
        region = args.region or config.get("region")
        ssm = boto3.Session(profile_name=args.profile, region_name=region).client("ssm")
        push(ssm, config, args.dry_run)
        return

    existing = tomllib.loads(args.config.read_text()) if args.config.exists() else {}
    prefix = args.prefix or existing.get("project_prefix")
    region = args.region or existing.get("region")
    if not prefix:
        sys.exit("pull needs --prefix when there is no config file to read it from")
    ssm = boto3.Session(profile_name=args.profile, region_name=region).client("ssm")
    args.config.write_text(pull(ssm, prefix, ssm.meta.region_name))
    print(f"wrote {args.config}")


if __name__ == "__main__":
    main()
