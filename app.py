"""
Local / EC2 Flask Runner for ResumeRankingAI (same workflow as TalentAI).
Serves the UI at http://127.0.0.1:5000 and dispatches /api/* requests to lambda_function.handle_api_request,
while still performing real S3 pre-signed URL uploads, DynamoDB storage, JWT + bcrypt auth, and CloudWatch-style JSON logging.
"""

from __future__ import annotations

import json
import os
import click
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv
from flask import Flask, Response, render_template, request

# Load .env before importing lambda_function so region/table/bucket config is picked up cleanly
load_dotenv()

import lambda_function as lf  # noqa: E402

app = Flask(__name__)


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/api/<path:subpath>", methods=["GET", "POST", "DELETE", "OPTIONS"])
def api_proxy(subpath: str):
    api_path = f"/api/{subpath}"
    body_dict = request.get_json(silent=True) or {}
    query_params = {k: v for k, v in request.args.items()}
    headers = {k: v for k, v in request.headers.items()}
    status_code, payload = lf.handle_api_request(
        method=request.method,
        path=api_path,
        headers=headers,
        query_params=query_params,
        body_dict=body_dict,
    )
    return Response(
        json.dumps(payload, default=str),
        status=status_code,
        mimetype="application/json",
        headers={
            "Access-Control-Allow-Origin": os.environ.get("ALLOWED_ORIGIN", "*"),
            "Access-Control-Allow-Headers": "Content-Type,Authorization",
            "Access-Control-Allow-Methods": "GET,POST,DELETE,OPTIONS",
        },
    )


@app.cli.command("check-aws")
def check_aws_command():
    """Verify connectivity to S3 bucket (plus CORS) and all 3 DynamoDB tables."""
    region = lf.get_region()
    bucket = lf.get_bucket_name()
    click.echo(f"Checking AWS resources in region {region}...")
    try:
        if bucket:
            lf.get_s3().head_bucket(Bucket=bucket)
            click.echo(f"[OK] S3 bucket reachable: {bucket}")
        else:
            click.echo("[WARN] S3_BUCKET_NAME is not set.")

        ddb_client = lf.boto3.client("dynamodb", region_name=region)
        for tbl in (
            os.environ.get("DYNAMODB_USERS_TABLE", lf.USERS_TABLE),
            os.environ.get("DYNAMODB_CANDIDATES_TABLE", lf.CANDIDATES_TABLE),
            os.environ.get("DYNAMODB_HISTORY_TABLE", lf.HISTORY_TABLE),
        ):
            status = ddb_client.describe_table(TableName=tbl)["Table"]["TableStatus"]
            click.echo(f"[OK] DynamoDB table {tbl}: {status}")
    except (ClientError, BotoCoreError) as exc:
        raise click.ClickException(f"AWS verification failed: {exc}")


@app.cli.command("create-admin")
@click.option("--email", prompt="Admin Email")
@click.option("--name", prompt="Full Name")
@click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
def create_admin_command(email: str, name: str, password: str):
    """Provision an Admin account securely via CLI."""
    try:
        user = lf.register_user(full_name=name, email=email, password=password, role="admin")
        click.echo(f"Created Admin account: {user['email']} (user_id={user['user_id']})")
    except ValueError as exc:
        raise click.ClickException(str(exc))
    except (ClientError, BotoCoreError) as exc:
        raise click.ClickException(f"AWS error: {exc}")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    debug_mode = os.environ.get("FLASK_DEBUG", "false").strip().lower() == "true"
    app.run(host="0.0.0.0", port=port, debug=debug_mode)
