"""
AI-Based Resume Ranking and Candidate Filtering Platform
Serverless AWS Lambda backend (API Gateway HTTP API v2 / REST API v1) + shared business logic.
Integrates JWT + bcrypt auth, S3 pre-signed direct uploads, PyPDF2/python-docx parsing,
AI-weighted candidate ranking, DynamoDB persistence with pagination, chatbot assistant, and CloudWatch logging.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import bcrypt
import boto3
import jwt
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError
from docx import Document
from PyPDF2 import PdfReader

# ---------------------------------------------------------------------------
# Structured CloudWatch Logging
# ---------------------------------------------------------------------------
logger = logging.getLogger("resumeranking")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())


def log_cloudwatch_event(event_name: str, level: str = "INFO", **fields: Any) -> None:
    """Emit structured JSON logs to CloudWatch without logging secrets or raw PII."""
    record = {
        "timestamp": utc_now_iso(),
        "service": "ResumeRankingAI",
        "event": event_name,
        **fields,
    }
    msg = json.dumps(record, default=str)
    if level == "ERROR":
        logger.error(msg)
    elif level == "WARNING":
        logger.warning(msg)
    else:
        logger.info(msg)


# ---------------------------------------------------------------------------
# Environment & Constants
# ---------------------------------------------------------------------------
def _get_jwt_secret() -> str:
    secret = os.environ.get("JWT_SECRET_KEY", "").strip()
    if not secret:
        # Ephemeral fallback for local dev only; set JWT_SECRET_KEY in .env / SAM parameters.
        secret = secrets.token_hex(32)
        os.environ["JWT_SECRET_KEY"] = secret
        log_cloudwatch_event(
            "JWT_SECRET_EPHEMERAL",
            level="WARNING",
            detail="JWT_SECRET_KEY not set; generated ephemeral secret for this runtime.",
        )
    return secret


AWS_REGION = os.environ.get("AWS_REGION", "us-east-1").strip() or "us-east-1"
S3_BUCKET_NAME = os.environ.get("S3_BUCKET_NAME", "").strip()
USERS_TABLE = os.environ.get("DYNAMODB_USERS_TABLE", "ResumeRanking_Users").strip()
CANDIDATES_TABLE = os.environ.get("DYNAMODB_CANDIDATES_TABLE", "ResumeRanking_Candidates").strip()
HISTORY_TABLE = os.environ.get("DYNAMODB_HISTORY_TABLE", "ResumeRanking_UploadHistory").strip()
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*").strip() or "*"
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "5"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
JWT_EXP_HOURS = int(os.environ.get("JWT_EXP_HOURS", "24"))

ALLOWED_EXTENSIONS = {"pdf", "docx", "txt"}

SKILL_CATALOG: List[Tuple[str, str]] = [
    ("Python", r"\bpython\b"),
    ("Java", r"\bjava\b(?!script)"),
    ("JavaScript", r"\b(?:javascript|js)\b"),
    ("TypeScript", r"\b(?:typescript|ts)\b"),
    ("React", r"\b(?:react|reactjs|react\.js)\b"),
    ("Node.js", r"\b(?:node\.js|nodejs|express\.js)\b"),
    ("Tailwind CSS", r"\b(?:tailwind|tailwindcss|tailwind css)\b"),
    ("HTML/CSS", r"\b(?:html5?|css3?|html/css)\b"),
    ("SQL", r"\b(?:sql|postgresql|mysql|sqlite)\b"),
    ("DynamoDB", r"\b(?:dynamodb|nosql|mongodb)\b"),
    ("AWS", r"\b(?:aws|amazon web services|ec2|s3|lambda|api gateway|cloudwatch|aws sam)\b"),
    ("Docker", r"\b(?:docker|containers?)\b"),
    ("Kubernetes", r"\b(?:kubernetes|k8s)\b"),
    ("Flask", r"\bflask\b"),
    ("FastAPI", r"\bfastapi\b"),
    ("Django", r"\bdjango\b"),
    ("Git", r"\b(?:git|github|gitlab)\b"),
    ("CI/CD", r"\b(?:ci/cd|cicd|github actions|jenkins)\b"),
    ("Terraform", r"\bterraform\b"),
    ("Linux", r"\b(?:linux|ubuntu|bash)\b"),
    ("REST API", r"\b(?:rest\s*apis?|restful|openapi)\b"),
    ("Machine Learning", r"\b(?:machine learning|ml|scikit-learn|tensorflow|pytorch|nlp)\b"),
    ("Pandas", r"\bpandas\b"),
    ("Agile", r"\b(?:agile|scrum|kanban|jira)\b"),
]

ROLE_TARGET_SKILLS: Dict[str, List[str]] = {
    "Full-Stack Cloud Developer": ["Python", "React", "TypeScript", "AWS", "DynamoDB", "REST API", "Git", "Tailwind CSS"],
    "Backend & Serverless Engineer": ["Python", "AWS", "DynamoDB", "Flask", "FastAPI", "Docker", "REST API", "CI/CD"],
    "Data & ML Engineer": ["Python", "Machine Learning", "Pandas", "SQL", "AWS", "Docker", "Git", "Linux"],
    "Frontend React Engineer": ["JavaScript", "TypeScript", "React", "Tailwind CSS", "HTML/CSS", "REST API", "Git", "Agile"],
    "General Software Engineer": ["Python", "JavaScript", "SQL", "AWS", "Git", "REST API", "Docker", "Agile"],
}

ACTION_VERBS = {
    "achieved", "architected", "automated", "built", "created", "decreased",
    "delivered", "designed", "developed", "drove", "engineered", "enhanced",
    "implemented", "improved", "increased", "launched", "led", "managed",
    "migrated", "optimized", "orchestrated", "reduced", "scaled", "streamlined",
}

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)?\d{3}[\s.-]?\d{4}(?!\d)"
)
YEARS_EXP_RE = re.compile(r"\b(\d{1,2})\+?\s*(?:years?|yrs?)\b", re.IGNORECASE)
METRIC_RE = re.compile(
    r"(?:\b\d+(?:\.\d+)?%|\$\s?\d[\d,]*(?:\.\d+)?[kKmMbB]?|\b\d+(?:\+|x)\b|"
    r"\b\d+\s+(?:users|clients|requests|ms|hours|days|projects|engineers|microservices)\b)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# AWS Helpers & DynamoDB Pagination
# ---------------------------------------------------------------------------
def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_region() -> str:
    return os.environ.get("AWS_REGION", AWS_REGION).strip() or "us-east-1"


def get_bucket_name() -> str:
    return os.environ.get("S3_BUCKET_NAME", S3_BUCKET_NAME).strip()


def get_ddb():
    return boto3.resource("dynamodb", region_name=get_region())


def get_s3():
    return boto3.client("s3", region_name=get_region())


def from_decimal(obj: Any) -> Any:
    if isinstance(obj, list):
        return [from_decimal(v) for v in obj]
    if isinstance(obj, dict):
        return {k: from_decimal(v) for k, v in obj.items()}
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    return obj


def ddb_query_all(table, **kwargs) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    resp = table.query(**kwargs)
    items.extend(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
    return [from_decimal(item) for item in items]


def ddb_scan_all(table, **kwargs) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    resp = table.scan(**kwargs)
    items.extend(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
    return [from_decimal(item) for item in items]


def sanitize_filename(name: str) -> str:
    base = os.path.basename(name or "").strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    return cleaned[:120] or "resume.txt"


# ---------------------------------------------------------------------------
# JWT & bcrypt Security
# ---------------------------------------------------------------------------
def hash_password(plain_password: str) -> str:
    hashed = bcrypt.hashpw(plain_password.encode("utf-8"), bcrypt.gensalt(rounds=12))
    return hashed.decode("utf-8")


def verify_password(plain_password: str, stored_hash: str) -> bool:
    try:
        return bcrypt.checkpw(plain_password.encode("utf-8"), stored_hash.encode("utf-8"))
    except ValueError:
        return False


def create_jwt_token(user_item: Dict[str, Any]) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_item["user_id"],
        "email": user_item["email"],
        "full_name": user_item.get("full_name", user_item["email"]),
        "role": user_item.get("role", "recruiter"),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=JWT_EXP_HOURS)).timestamp()),
    }
    return jwt.encode(payload, _get_jwt_secret(), algorithm="HS256")


def decode_jwt_token(auth_header: Optional[str]) -> Optional[Dict[str, Any]]:
    if not auth_header or not auth_header.startswith("Bearer "):
        return None
    token = auth_header[7:].strip()
    if not token:
        return None
    try:
        return jwt.decode(token, _get_jwt_secret(), algorithms=["HS256"])
    except jwt.PyJWTError:
        return None


# ---------------------------------------------------------------------------
# User Operations (DynamoDB)
# ---------------------------------------------------------------------------
def get_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    table = get_ddb().Table(os.environ.get("DYNAMODB_USERS_TABLE", USERS_TABLE))
    items = ddb_query_all(
        table,
        IndexName="EmailIndex",
        KeyConditionExpression=Key("email").eq(email.lower().strip()),
        Limit=1,
    )
    return items[0] if items else None


def register_user(full_name: str, email: str, password: str, role: str = "recruiter") -> Dict[str, Any]:
    if role not in {"recruiter", "admin"}:
        raise ValueError("Invalid role.")
    norm_email = email.lower().strip()
    if len(full_name.strip()) < 2:
        raise ValueError("Full name must be at least 2 characters.")
    if not EMAIL_RE.fullmatch(norm_email):
        raise ValueError("Please provide a valid email address.")
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    if get_user_by_email(norm_email):
        raise ValueError("An account with this email already exists.")

    user_item = {
        "user_id": f"usr_{uuid.uuid4().hex[:12]}",
        "email": norm_email,
        "full_name": full_name.strip(),
        "password_hash": hash_password(password),
        "role": role,
        "created_at": utc_now_iso(),
    }
    table = get_ddb().Table(os.environ.get("DYNAMODB_USERS_TABLE", USERS_TABLE))
    table.put_item(Item=user_item, ConditionExpression="attribute_not_exists(user_id)")
    log_cloudwatch_event("USER_REGISTERED", user_id=user_item["user_id"], role=role)
    return user_item


# ---------------------------------------------------------------------------
# Resume Extraction, NLP & AI Ranking Engine
# ---------------------------------------------------------------------------
def validate_resume_bytes(ext: str, raw_bytes: bytes) -> Tuple[bool, str]:
    if not raw_bytes:
        return False, "Uploaded S3 object is empty."
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        return False, f"File exceeds the {MAX_UPLOAD_MB} MB size limit."
    if ext == "pdf" and not raw_bytes.lstrip().startswith(b"%PDF"):
        return False, "Invalid PDF file signature."
    if ext == "docx" and not raw_bytes.startswith(b"PK"):
        return False, "Invalid DOCX archive signature."
    if ext == "txt" and b"\x00" in raw_bytes[:1024]:
        return False, "Binary data detected inside .txt file."
    return True, ""


def extract_text_from_bytes(ext: str, raw_bytes: bytes) -> str:
    if ext == "pdf":
        reader = PdfReader(io.BytesIO(raw_bytes))
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
        text = "\n".join(p for p in pages if p)
    elif ext == "docx":
        doc = Document(io.BytesIO(raw_bytes))
        parts = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                row_txt = " | ".join(c.text.strip() for c in row.cells if c.text.strip())
                if row_txt:
                    parts.append(row_txt)
        text = "\n".join(parts)
    elif ext == "txt":
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            text = raw_bytes.decode("latin-1", errors="replace")
    else:
        raise ValueError(f"Unsupported extension: .{ext}")

    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def extract_candidate_name(text: str, fallback_filename: str) -> str:
    skip = {"resume", "curriculum", "vitae", "cv", "summary", "experience", "education", "skills"}
    for line in [ln.strip() for ln in text.splitlines()[:10] if ln.strip()]:
        if "@" in line or "http" in line.lower() or re.search(r"\d{4,}", line):
            continue
        cleaned = re.sub(r"[^A-Za-z\s.'-]", " ", line).strip()
        words = [w for w in cleaned.split() if len(w) >= 2]
        if 2 <= len(words) <= 4 and not {w.lower() for w in words}.intersection(skip):
            if all(w[0].isupper() for w in words if w[0].isalpha()):
                return " ".join(w.title() for w in words)

    email_m = EMAIL_RE.search(text)
    if email_m:
        parts = [p for p in re.split(r"[._-]+", email_m.group(0).split("@")[0]) if p.isalpha()]
        if parts:
            return " ".join(p.title() for p in parts[:3])

    stem = os.path.splitext(fallback_filename)[0]
    return re.sub(r"[_-]+", " ", stem).strip().title() or "Unknown Candidate"


def analyze_and_rank_resume(
    text: str,
    original_filename: str,
    target_role: str = "Full-Stack Cloud Developer",
) -> Dict[str, Any]:
    emails = EMAIL_RE.findall(text)
    phones = PHONE_RE.findall(text)
    candidate_name = extract_candidate_name(text, original_filename)

    matched_skills: List[str] = []
    for skill_name, pattern in SKILL_CATALOG:
        if re.search(pattern, text, re.IGNORECASE):
            matched_skills.append(skill_name)

    role_skills = ROLE_TARGET_SKILLS.get(target_role, ROLE_TARGET_SKILLS["General Software Engineer"])
    role_matched = [s for s in role_skills if s in matched_skills]
    missing_role_skills = [s for s in role_skills if s not in matched_skills]

    # Years of experience heuristic
    years_matches = [int(y) for y in YEARS_EXP_RE.findall(text) if int(y) <= 40]
    estimated_years = max(years_matches) if years_matches else 0

    words = re.findall(r"\b[\w'/-]+\b", text)
    word_count = len(words)
    lower_words = [w.lower() for w in words]
    action_hits = len({w for w in lower_words if w in ACTION_VERBS})
    metric_hits = len(METRIC_RE.findall(text))

    # Weighted AI Ranking Score (0-100)
    # 1. Role Skill Alignment (0-45)
    role_ratio = len(role_matched) / max(1, len(role_skills))
    role_alignment_score = round(role_ratio * 45)

    # 2. Technical Breadth across 24-skill catalog (0-20)
    breadth_score = min(20, len(matched_skills) * 2)

    # 3. Quantified Impact & Action Verbs (0-20)
    impact_score = min(20, action_hits * 2 + metric_hits * 3)

    # 4. Experience & Structure Completeness (0-15)
    exp_pts = min(9, estimated_years * 2) if estimated_years else (3 if word_count >= 180 else 1)
    contact_pts = (3 if emails else 0) + (3 if phones else 0)
    experience_structure_score = min(15, exp_pts + contact_pts)

    overall_rank_score = min(
        100,
        role_alignment_score + breadth_score + impact_score + experience_structure_score,
    )

    if overall_rank_score >= 80:
        tier = "Strong Match"
    elif overall_rank_score >= 60:
        tier = "Good Fit"
    elif overall_rank_score >= 40:
        tier = "Potential"
    else:
        tier = "Needs Review"

    summary_parts = [
        f"Matched {len(role_matched)}/{len(role_skills)} core skills for {target_role}",
        f"{len(matched_skills)} total catalog skills detected",
    ]
    if estimated_years:
        summary_parts.append(f"~{estimated_years} yrs experience mentioned")
    if metric_hits:
        summary_parts.append(f"{metric_hits} quantified impact metrics")

    return {
        "candidate_name": candidate_name,
        "candidate_email": emails[0] if emails else "Not detected",
        "candidate_phone": phones[0].strip() if phones else "Not detected",
        "target_role": target_role,
        "skills": matched_skills,
        "skill_count": len(matched_skills),
        "role_matched_skills": role_matched,
        "missing_role_skills": missing_role_skills,
        "estimated_years_exp": estimated_years,
        "word_count": word_count,
        "metric_count": metric_hits,
        "action_verb_count": action_hits,
        "role_alignment_score": role_alignment_score,
        "breadth_score": breadth_score,
        "impact_score": impact_score,
        "experience_structure_score": experience_structure_score,
        "overall_rank_score": overall_rank_score,
        "recommendation_tier": tier,
        "ai_summary": "; ".join(summary_parts) + ".",
        "text_preview": text[:1000],
    }


# ---------------------------------------------------------------------------
# Upload History & Candidate Queries (DynamoDB)
# ---------------------------------------------------------------------------
def record_upload_history(
    owner_user_id: str,
    candidate_id: str,
    filename: str,
    s3_key: str,
    status: str,
    detail: str,
    score: Optional[int] = None,
) -> Dict[str, Any]:
    now = utc_now_iso()
    item: Dict[str, Any] = {
        "owner_user_id": owner_user_id,
        "uploaded_at_id": f"{now}#{candidate_id}#{uuid.uuid4().hex[:6]}",
        "candidate_id": candidate_id,
        "original_filename": filename,
        "s3_key": s3_key,
        "status": status,
        "detail": detail[:400],
        "created_at": now,
    }
    if score is not None:
        item["overall_rank_score"] = score
    table = get_ddb().Table(os.environ.get("DYNAMODB_HISTORY_TABLE", HISTORY_TABLE))
    table.put_item(Item=item)
    return item


def get_candidates_for_claims(claims: Dict[str, Any]) -> List[Dict[str, Any]]:
    table = get_ddb().Table(os.environ.get("DYNAMODB_CANDIDATES_TABLE", CANDIDATES_TABLE))
    if claims.get("role") == "admin":
        items = ddb_scan_all(table)
    else:
        items = ddb_query_all(
            table,
            IndexName="OwnerIndex",
            KeyConditionExpression=Key("owner_user_id").eq(claims["sub"]),
        )
    items.sort(key=lambda c: (-int(c.get("overall_rank_score", 0)), c.get("created_at", "")))
    return items


def get_history_for_claims(claims: Dict[str, Any]) -> List[Dict[str, Any]]:
    table = get_ddb().Table(os.environ.get("DYNAMODB_HISTORY_TABLE", HISTORY_TABLE))
    if claims.get("role") == "admin":
        items = ddb_scan_all(table)
    else:
        items = ddb_query_all(
            table,
            KeyConditionExpression=Key("owner_user_id").eq(claims["sub"]),
            ScanIndexForward=False,
        )
    items.sort(key=lambda h: h.get("created_at", ""), reverse=True)
    return items[:100]


# ---------------------------------------------------------------------------
# Chatbot Assistant Engine
# ---------------------------------------------------------------------------
def answer_chatbot_query(question: str, candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
    q = (question or "").strip()
    q_low = q.lower()
    if not q:
        return {
            "reply": "Ask me about your ranked candidates — for example: 'Show top 3 candidates', 'Who knows Python and AWS?', or 'Candidates scoring above 70'.",
            "matched_candidates": [],
        }

    if not candidates:
        return {
            "reply": "No resumes have been processed yet. Upload one or more PDF, DOCX, or TXT resumes first, then ask me to rank or filter them.",
            "matched_candidates": [],
        }

    # Detect mentioned skills from SKILL_CATALOG
    requested_skills = [
        name for name, pat in SKILL_CATALOG if re.search(pat, q, re.IGNORECASE)
    ]

    # Detect minimum score filter (e.g., "above 75", ">= 80", "over 60")
    score_match = re.search(r"(?:above|over|>=|at least|min(?:imum)?)\s*(\d{1,3})", q_low)
    min_score = min(100, int(score_match.group(1))) if score_match else 0

    # Detect top-N request (e.g., "top 3", "best 5")
    top_match = re.search(r"(?:top|best)\s*(\d{1,2})", q_low)
    top_n = max(1, min(20, int(top_match.group(1)))) if top_match else 5

    filtered = []
    for c in candidates:
        score = int(c.get("overall_rank_score", 0))
        skills = c.get("skills", [])
        if score < min_score:
            continue
        if requested_skills and not all(s in skills for s in requested_skills):
            continue
        filtered.append(c)

    if any(w in q_low for w in ("average", "stats", "summary", "overview", "how many")):
        avg = round(sum(int(c.get("overall_rank_score", 0)) for c in candidates) / len(candidates), 1)
        strong = sum(1 for c in candidates if int(c.get("overall_rank_score", 0)) >= 80)
        best = candidates[0]
        reply = (
            f"You have {len(candidates)} ranked candidate(s) with an average score of {avg}/100 "
            f"and {strong} Strong Match candidate(s) (>=80). "
            f"Top ranked is {best['candidate_name']} at {best['overall_rank_score']}/100 "
            f"({best['recommendation_tier']})."
        )
        return {"reply": reply, "matched_candidates": candidates[:3]}

    if any(w in q_low for w in ("missing", "gap", "weak", "improve")):
        target = filtered[0] if filtered else candidates[0]
        missing = target.get("missing_role_skills", [])
        reply = (
            f"For {target['candidate_name']} ({target['overall_rank_score']}/100, {target.get('target_role')}): "
            + (
                f"missing target skills are {', '.join(missing)}."
                if missing
                else "all target role skills are covered!"
            )
        )
        return {"reply": reply, "matched_candidates": [target]}

    if not filtered:
        criteria = []
        if requested_skills:
            criteria.append(f"skills [{', '.join(requested_skills)}]")
        if min_score:
            criteria.append(f"score >= {min_score}")
        return {
            "reply": f"No candidates matched {' and '.join(criteria) or 'that filter'}. Try lowering the score threshold or checking fewer skills.",
            "matched_candidates": [],
        }

    selected = filtered[:top_n]
    lines = [
        f"{idx}. {c['candidate_name']} — {c['overall_rank_score']}/100 ({c['recommendation_tier']}) | "
        f"Skills: {', '.join(c.get('skills', [])[:6]) or 'None'}"
        for idx, c in enumerate(selected, start=1)
    ]
    heading = f"Found {len(filtered)} matching candidate(s)"
    if requested_skills:
        heading += f" with {', '.join(requested_skills)}"
    if min_score:
        heading += f" scoring >= {min_score}"
    reply = heading + ":\n" + "\n".join(lines)
    return {"reply": reply, "matched_candidates": selected}


# ---------------------------------------------------------------------------
# HTTP Route Logic (Shared by AWS Lambda + Local Flask Runner)
# ---------------------------------------------------------------------------
def handle_api_request(
    method: str,
    path: str,
    headers: Dict[str, str],
    query_params: Dict[str, str],
    body_dict: Dict[str, Any],
) -> Tuple[int, Dict[str, Any]]:
    started = time.time()
    norm_headers = {k.lower(): v for k, v in (headers or {}).items()}
    method = method.upper()

    if method == "OPTIONS":
        return 200, {"ok": True}

    if path == "/api/health" and method == "GET":
        return 200, {
            "status": "ok",
            "service": "ResumeRankingAI",
            "region": get_region(),
            "s3_configured": bool(get_bucket_name()),
        }

    if path == "/api/register" and method == "POST":
        try:
            user = register_user(
                full_name=str(body_dict.get("full_name", "")),
                email=str(body_dict.get("email", "")),
                password=str(body_dict.get("password", "")),
                role="recruiter",
            )
            token = create_jwt_token(user)
            return 201, {
                "token": token,
                "user": {
                    "user_id": user["user_id"],
                    "email": user["email"],
                    "full_name": user["full_name"],
                    "role": user["role"],
                },
            }
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except (ClientError, BotoCoreError) as exc:
            log_cloudwatch_event("REGISTER_AWS_ERROR", level="ERROR", detail=str(exc))
            return 502, {"error": "AWS DynamoDB error during registration."}

    if path == "/api/login" and method == "POST":
        email = str(body_dict.get("email", "")).lower().strip()
        password = str(body_dict.get("password", ""))
        if not email or not password:
            return 400, {"error": "Email and password are required."}
        try:
            user = get_user_by_email(email)
        except (ClientError, BotoCoreError) as exc:
            log_cloudwatch_event("LOGIN_AWS_ERROR", level="ERROR", detail=str(exc))
            return 502, {"error": "Unable to reach DynamoDB users table."}

        if not user or not verify_password(password, user["password_hash"]):
            return 401, {"error": "Invalid email or password."}

        token = create_jwt_token(user)
        log_cloudwatch_event("USER_LOGIN", user_id=user["user_id"], role=user.get("role", "recruiter"))
        return 200, {
            "token": token,
            "user": {
                "user_id": user["user_id"],
                "email": user["email"],
                "full_name": user.get("full_name", email),
                "role": user.get("role", "recruiter"),
            },
        }

    # Protected routes below require valid JWT
    claims = decode_jwt_token(norm_headers.get("authorization"))
    if not claims:
        return 401, {"error": "Authentication required. Please log in."}

    if path == "/api/me" and method == "GET":
        return 200, {
            "user": {
                "user_id": claims["sub"],
                "email": claims["email"],
                "full_name": claims.get("full_name", claims["email"]),
                "role": claims.get("role", "recruiter"),
            },
            "roles_available": list(ROLE_TARGET_SKILLS.keys()),
            "skill_catalog": [s for s, _ in SKILL_CATALOG],
        }

    if path == "/api/presign-upload" and method == "POST":
        bucket = get_bucket_name()
        if not bucket:
            return 500, {"error": "S3_BUCKET_NAME is not configured."}
        filename = sanitize_filename(str(body_dict.get("filename", "")))
        if "." not in filename or filename.rsplit(".", 1)[1].lower() not in ALLOWED_EXTENSIONS:
            return 400, {"error": "Only .pdf, .docx, and .txt resumes are supported."}

        size_bytes = int(body_dict.get("size_bytes") or 0)
        if size_bytes <= 0 or size_bytes > MAX_UPLOAD_BYTES:
            return 400, {"error": f"File size must be between 1 byte and {MAX_UPLOAD_MB} MB."}

        ext = filename.rsplit(".", 1)[1].lower()
        default_ctypes = {
            "pdf": "application/pdf",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "txt": "text/plain",
        }
        content_type = str(body_dict.get("content_type") or default_ctypes[ext]).strip()
        candidate_id = f"cand_{uuid.uuid4().hex[:12]}"
        s3_key = f"uploads/{claims['sub']}/{candidate_id}_{filename}"

        try:
            presigned_url = get_s3().generate_presigned_url(
                ClientMethod="put_object",
                Params={
                    "Bucket": bucket,
                    "Key": s3_key,
                    "ContentType": content_type,
                },
                ExpiresIn=300,
            )
            record_upload_history(
                owner_user_id=claims["sub"],
                candidate_id=candidate_id,
                filename=filename,
                s3_key=s3_key,
                status="PRESIGNED_URL_ISSUED",
                detail="Issued 5-minute S3 PUT pre-signed URL for direct browser upload.",
            )
            log_cloudwatch_event(
                "PRESIGNED_URL_GENERATED",
                user_id=claims["sub"],
                candidate_id=candidate_id,
            )
            return 200, {
                "candidate_id": candidate_id,
                "s3_bucket": bucket,
                "s3_key": s3_key,
                "content_type": content_type,
                "upload_url": presigned_url,
                "original_filename": filename,
            }
        except (ClientError, BotoCoreError) as exc:
            log_cloudwatch_event("PRESIGN_AWS_ERROR", level="ERROR", detail=str(exc))
            return 502, {"error": "Failed to generate S3 pre-signed URL."}

    if path == "/api/process-resume" and method == "POST":
        bucket = get_bucket_name()
        candidate_id = str(body_dict.get("candidate_id", "")).strip()
        s3_key = str(body_dict.get("s3_key", "")).strip()
        original_filename = sanitize_filename(str(body_dict.get("original_filename", "")))
        target_role = str(body_dict.get("target_role", "Full-Stack Cloud Developer")).strip()
        if target_role not in ROLE_TARGET_SKILLS:
            target_role = "Full-Stack Cloud Developer"

        expected_prefix = f"uploads/{claims['sub']}/"
        if not candidate_id or not s3_key.startswith(expected_prefix):
            return 403, {"error": "Invalid or unauthorized S3 object key."}
        if "." not in original_filename or original_filename.rsplit(".", 1)[1].lower() not in ALLOWED_EXTENSIONS:
            return 400, {"error": "Unsupported file extension."}

        ext = original_filename.rsplit(".", 1)[1].lower()
        try:
            obj = get_s3().get_object(Bucket=bucket, Key=s3_key)
            raw_bytes = obj["Body"].read()
            valid, err_msg = validate_resume_bytes(ext, raw_bytes)
            if not valid:
                record_upload_history(
                    claims["sub"], candidate_id, original_filename, s3_key, "FAILED", err_msg
                )
                return 400, {"error": err_msg}

            text = extract_text_from_bytes(ext, raw_bytes)
            analysis = analyze_and_rank_resume(text, original_filename, target_role=target_role)
            now = utc_now_iso()

            candidate_item = {
                "candidate_id": candidate_id,
                "owner_user_id": claims["sub"],
                "uploaded_by_email": claims["email"],
                "original_filename": original_filename,
                "file_type": ext.upper(),
                "s3_bucket": bucket,
                "s3_key": s3_key,
                **analysis,
                "created_at": now,
            }

            table = get_ddb().Table(os.environ.get("DYNAMODB_CANDIDATES_TABLE", CANDIDATES_TABLE))
            table.put_item(Item=candidate_item, ConditionExpression="attribute_not_exists(candidate_id)")

            record_upload_history(
                owner_user_id=claims["sub"],
                candidate_id=candidate_id,
                filename=original_filename,
                s3_key=s3_key,
                status="COMPLETED",
                detail=f"Ranked {analysis['overall_rank_score']}/100 ({analysis['recommendation_tier']}) for {target_role}.",
                score=analysis["overall_rank_score"],
            )
            elapsed_ms = round((time.time() - started) * 1000, 1)
            log_cloudwatch_event(
                "RESUME_PROCESSED",
                user_id=claims["sub"],
                candidate_id=candidate_id,
                score=analysis["overall_rank_score"],
                duration_ms=elapsed_ms,
            )
            return 201, {"candidate": candidate_item}
        except (ClientError, BotoCoreError) as exc:
            log_cloudwatch_event("PROCESS_AWS_ERROR", level="ERROR", detail=str(exc), candidate_id=candidate_id)
            return 502, {"error": "AWS error reading from S3 or saving to DynamoDB."}
        except Exception as exc:
            log_cloudwatch_event("PROCESS_PARSE_ERROR", level="ERROR", detail=str(exc), candidate_id=candidate_id)
            return 400, {"error": "Could not parse the uploaded resume file."}

    if path == "/api/candidates" and method == "GET":
        try:
            items = get_candidates_for_claims(claims)
            q_text = (query_params.get("q") or "").strip().lower()
            skill_filter = (query_params.get("skill") or "").strip()
            tier_filter = (query_params.get("tier") or "").strip()
            min_score_raw = (query_params.get("min_score") or "").strip()
            min_score = int(min_score_raw) if min_score_raw.isdigit() else 0

            filtered = []
            for c in items:
                if int(c.get("overall_rank_score", 0)) < min_score:
                    continue
                if skill_filter and skill_filter not in c.get("skills", []):
                    continue
                if tier_filter and c.get("recommendation_tier") != tier_filter:
                    continue
                if q_text:
                    haystack = " ".join(
                        [
                            str(c.get("candidate_name", "")),
                            str(c.get("candidate_email", "")),
                            str(c.get("target_role", "")),
                            " ".join(c.get("skills", [])),
                        ]
                    ).lower()
                    if q_text not in haystack:
                        continue
                filtered.append(c)

            history = get_history_for_claims(claims)
            return 200, {
                "candidates": filtered,
                "total_count": len(items),
                "history": history,
            }
        except (ClientError, BotoCoreError) as exc:
            log_cloudwatch_event("LIST_CANDIDATES_ERROR", level="ERROR", detail=str(exc))
            return 502, {"error": "Failed to query candidates from DynamoDB."}

    if path.startswith("/api/candidates/") and method == "DELETE":
        candidate_id = path.rsplit("/", 1)[-1].strip()
        table = get_ddb().Table(os.environ.get("DYNAMODB_CANDIDATES_TABLE", CANDIDATES_TABLE))
        try:
            resp = table.get_item(Key={"candidate_id": candidate_id})
            item = resp.get("Item")
            if not item:
                return 404, {"error": "Candidate record not found."}
            if item.get("owner_user_id") != claims["sub"] and claims.get("role") != "admin":
                return 403, {"error": "Forbidden: you cannot delete another user's candidate."}

            if item.get("s3_bucket") and item.get("s3_key"):
                get_s3().delete_object(Bucket=item["s3_bucket"], Key=item["s3_key"])
            table.delete_item(Key={"candidate_id": candidate_id})
            record_upload_history(
                claims["sub"],
                candidate_id,
                item.get("original_filename", ""),
                item.get("s3_key", ""),
                "DELETED",
                "Removed candidate record and S3 object.",
            )
            log_cloudwatch_event("CANDIDATE_DELETED", user_id=claims["sub"], candidate_id=candidate_id)
            return 200, {"deleted": candidate_id}
        except (ClientError, BotoCoreError) as exc:
            log_cloudwatch_event("DELETE_CANDIDATE_ERROR", level="ERROR", detail=str(exc))
            return 502, {"error": "Failed to delete candidate from AWS."}

    if path.startswith("/api/candidates/") and path.endswith("/download") and method == "GET":
        parts = path.strip("/").split("/")
        if len(parts) == 4:
            candidate_id = parts[2]
            table = get_ddb().Table(os.environ.get("DYNAMODB_CANDIDATES_TABLE", CANDIDATES_TABLE))
            try:
                item = table.get_item(Key={"candidate_id": candidate_id}).get("Item")
                if not item:
                    return 404, {"error": "Candidate record not found."}
                if item.get("owner_user_id") != claims["sub"] and claims.get("role") != "admin":
                    return 403, {"error": "Forbidden."}
                url = get_s3().generate_presigned_url(
                    ClientMethod="get_object",
                    Params={"Bucket": item["s3_bucket"], "Key": item["s3_key"]},
                    ExpiresIn=180,
                )
                return 200, {"download_url": url}
            except (ClientError, BotoCoreError) as exc:
                log_cloudwatch_event("DOWNLOAD_URL_ERROR", level="ERROR", detail=str(exc))
                return 502, {"error": "Could not generate S3 download link."}

    if path == "/api/chatbot" and method == "POST":
        question = str(body_dict.get("question", ""))
        try:
            candidates = get_candidates_for_claims(claims)
            result = answer_chatbot_query(question, candidates)
            log_cloudwatch_event("CHATBOT_QUERY", user_id=claims["sub"], matched=len(result["matched_candidates"]))
            return 200, result
        except (ClientError, BotoCoreError) as exc:
            log_cloudwatch_event("CHATBOT_AWS_ERROR", level="ERROR", detail=str(exc))
            return 502, {"error": "Unable to fetch candidate data for chatbot."}

    return 404, {"error": f"Route not found: {method} {path}"}


# ---------------------------------------------------------------------------
# AWS Lambda Entry Point (API Gateway HTTP API v2 & REST API v1)
# ---------------------------------------------------------------------------
def _cors_headers() -> Dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Access-Control-Allow-Origin": os.environ.get("ALLOWED_ORIGIN", ALLOWED_ORIGIN),
        "Access-Control-Allow-Headers": "Content-Type,Authorization",
        "Access-Control-Allow-Methods": "GET,POST,DELETE,OPTIONS",
    }


def api_handler(event: Dict[str, Any], _context: Any) -> Dict[str, Any]:
    """AWS Lambda proxy handler for API Gateway."""
    req_ctx = event.get("requestContext", {})
    http_info = req_ctx.get("http", {})
    method = http_info.get("method") or event.get("httpMethod", "GET")
    raw_path = event.get("rawPath") or event.get("path", "/")
    # Strip optional API Gateway stage prefix (e.g. /Prod/api/... -> /api/...)
    stage = req_ctx.get("stage")
    if stage and raw_path.startswith(f"/{stage}/"):
        raw_path = raw_path[len(stage) + 1 :]

    headers = event.get("headers") or {}
    query_params = event.get("queryStringParameters") or {}

    raw_body = event.get("body") or ""
    if event.get("isBase64Encoded") and raw_body:
        raw_body = base64.b64decode(raw_body).decode("utf-8", errors="replace")

    try:
        body_dict = json.loads(raw_body) if raw_body else {}
    except json.JSONDecodeError:
        return {
            "statusCode": 400,
            "headers": _cors_headers(),
            "body": json.dumps({"error": "Invalid JSON payload."}),
        }

    status_code, payload = handle_api_request(method, raw_path, headers, query_params, body_dict)
    return {
        "statusCode": status_code,
        "headers": _cors_headers(),
        "body": json.dumps(payload, default=str),
    }
