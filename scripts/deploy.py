"""Create (or update) everything StayFinder needs in AWS. Safe to re-run.

  DynamoDB: stayfinder-hotels, stayfinder-bookings, stayfinder-sessions (on-demand)
  IAM role: stayfinder-lambda-role
  Lambda:   stayfinder-chat (python3.12) with a public Function URL

Run with:  .venv/Scripts/python scripts/deploy.py [--skip-seed]
"""
import json
import shutil
import subprocess
import sys
import time
import zipfile
from decimal import Decimal
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

REGION = "ap-south-1"
PREFIX = "stayfinder"
FUNCTION = f"{PREFIX}-chat"
ROLE = f"{PREFIX}-lambda-role"
MODEL_ID = "global.anthropic.claude-sonnet-4-6"
# Claude Sonnet 4.6 on Bedrock needs the 1.x SDK: 2.x sends an API version Bedrock accepts only for Claude 4.7+.
SDK_REQUIREMENT = "anthropic[bedrock]>=1,<2"

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
TABLES = {"hotels": "hotel_id", "bookings": "booking_id", "sessions": "session_id"}

session = boto3.Session(region_name=REGION)
ddb, iam, lam = session.client("dynamodb"), session.client("iam"), session.client("lambda")
account = session.client("sts").get_caller_identity()["Account"]


def ensure_tables():
    for name, key in TABLES.items():
        table = f"{PREFIX}-{name}"
        try:
            ddb.create_table(TableName=table, BillingMode="PAY_PER_REQUEST",
                             AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
                             KeySchema=[{"AttributeName": key, "KeyType": "HASH"}])
            print("created table", table)
        except ddb.exceptions.ResourceInUseException:
            print("table exists", table)
        ddb.get_waiter("table_exists").wait(TableName=table)


def seed_hotels():
    hotels = json.loads((ROOT / "data" / "hotels.json").read_text(encoding="utf-8"), parse_float=Decimal)
    table = session.resource("dynamodb").Table(f"{PREFIX}-hotels")
    with table.batch_writer() as bw:
        for h in hotels:
            bw.put_item(Item={k: v for k, v in h.items() if v is not None and v != ""})
    print(f"seeded {len(hotels)} hotels")


def ensure_role():
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                     "Principal": {"Service": "lambda.amazonaws.com"}}]}
    try:
        arn = iam.create_role(RoleName=ROLE, AssumeRolePolicyDocument=json.dumps(trust))["Role"]["Arn"]
        print("created role", ROLE)
        created = True
    except iam.exceptions.EntityAlreadyExistsException:
        arn = iam.get_role(RoleName=ROLE)["Role"]["Arn"]
        created = False
    iam.attach_role_policy(RoleName=ROLE,
                           PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole")
    policy = {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow",
         "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
                    "dynamodb:Scan", "dynamodb:Query"],
         "Resource": [f"arn:aws:dynamodb:{REGION}:{account}:table/{PREFIX}-{n}" for n in TABLES]},
        {"Effect": "Allow", "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
         # global inference profile + the foundation model it routes to in any region
         "Resource": [f"arn:aws:bedrock:{REGION}:{account}:inference-profile/{MODEL_ID}",
                      "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-4-6*"]},
    ]}
    iam.put_role_policy(RoleName=ROLE, PolicyName=f"{PREFIX}-access", PolicyDocument=json.dumps(policy))
    if created:
        print("waiting for the new role to propagate…")
        time.sleep(12)
    return arn


def build_zip():
    shutil.rmtree(BUILD, ignore_errors=True)
    pkg = BUILD / "pkg"
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", SDK_REQUIREMENT, "--target", str(pkg),
                    "--platform", "manylinux2014_x86_64", "--implementation", "cp", "--python-version", "3.12",
                    "--only-binary=:all:"], check=True)
    for f in ("lambda_function.py", "tools.py", "index.html"):
        shutil.copy(ROOT / "backend" / f, pkg / f)
    zip_path = BUILD / "function.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in pkg.rglob("*"):
            if p.is_file() and "__pycache__" not in p.parts:
                z.write(p, p.relative_to(pkg).as_posix())
    print(f"built {zip_path} ({zip_path.stat().st_size / 1e6:.1f} MB)")
    return zip_path.read_bytes()


def ensure_function(role_arn, code):
    env = {"Variables": {"MODEL_ID": MODEL_ID, "HOTELS_TABLE": f"{PREFIX}-hotels",
                         "BOOKINGS_TABLE": f"{PREFIX}-bookings", "SESSIONS_TABLE": f"{PREFIX}-sessions"}}
    try:
        lam.get_function(FunctionName=FUNCTION)
        lam.update_function_code(FunctionName=FUNCTION, ZipFile=code)
        lam.get_waiter("function_updated_v2").wait(FunctionName=FUNCTION)
        lam.update_function_configuration(FunctionName=FUNCTION, Environment=env, Timeout=120, MemorySize=512)
        print("updated function", FUNCTION)
    except lam.exceptions.ResourceNotFoundException:
        for attempt in range(5):
            try:
                lam.create_function(FunctionName=FUNCTION, Runtime="python3.12", Role=role_arn,
                                    Handler="lambda_function.lambda_handler", Code={"ZipFile": code},
                                    Timeout=120, MemorySize=512, Environment=env)
                break
            except ClientError as e:  # new IAM roles can take a few seconds to become assumable
                if "role" not in str(e).lower() or attempt == 4:
                    raise
                time.sleep(8)
        print("created function", FUNCTION)
    lam.get_waiter("function_active_v2").wait(FunctionName=FUNCTION)
    lam.get_waiter("function_updated_v2").wait(FunctionName=FUNCTION)

    try:
        url = lam.get_function_url_config(FunctionName=FUNCTION)["FunctionUrl"]
    except lam.exceptions.ResourceNotFoundException:
        url = lam.create_function_url_config(FunctionName=FUNCTION, AuthType="NONE")["FunctionUrl"]
    for sid, action, extra in [
        ("public-url", "lambda:InvokeFunctionUrl", {"FunctionUrlAuthType": "NONE"}),
        ("public-url-invoke", "lambda:InvokeFunction", {"InvokedViaFunctionUrl": True}),
    ]:
        try:
            lam.add_permission(FunctionName=FUNCTION, StatementId=sid, Action=action, Principal="*", **extra)
        except lam.exceptions.ResourceConflictException:
            pass
    return url


if __name__ == "__main__":
    ensure_tables()
    if "--skip-seed" not in sys.argv:
        seed_hotels()
    role_arn = ensure_role()
    url = ensure_function(role_arn, build_zip())
    print("\nStayFinder is live at:", url)
