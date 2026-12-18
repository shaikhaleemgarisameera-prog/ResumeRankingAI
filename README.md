# ResumeRankingAI — AI-Based Resume Ranking & Candidate Filtering Platform

A cloud-native resume screening and candidate ranking platform built for AWS. Users register and log in with **JWT (`PyJWT`) + `bcrypt`** security, upload PDF/DOCX/TXT resumes **directly to Amazon S3 using pre-signed URLs**, trigger **AWS Lambda / Flask** parsing & weighted AI-style candidate ranking, inspect upload history and ranked candidates in **Amazon DynamoDB**, filter candidates via an **interactive dashboard + chatbot assistant**, and monitor events with **Amazon CloudWatch** and **AWS SAM** (`template.yaml`).

## Architecture & AWS Services

| Service | Purpose |
|---|---|
| **Amazon S3 (Pre-Signed URLs + CORS)** | Browser uploads resumes directly to private S3 bucket via 5-minute pre-signed `PUT` URLs |
| **AWS Lambda + API Gateway** | Serverless API (`lambda_function.py`, `api_handler`) behind HTTP API (`template.yaml`) |
| **Amazon DynamoDB** | Stores `ResumeRanking_Users` (`EmailIndex`), `ResumeRanking_Candidates` (`OwnerIndex`), and `ResumeRanking_UploadHistory` |
| **Amazon CloudWatch** | Structured JSON logging + `AWS::Logs::LogGroup` + `ResumeRanking-ApiErrors` alarm |
| **AWS SAM (`template.yaml`)** | Infrastructure-as-Code deployment for API Gateway, Lambda, S3, DynamoDB, and CloudWatch |
| **Local / EC2 Flask Runner (`app.py`)** | Beginner-friendly local/EC2 mode (`same workflow as TalentAI`) serving `templates/index.html` and `/api/*` |

## Repository Structure

```text
ResumeRankingAI/
├── templates/
│   └── index.html          # Zero-build React + Tailwind UI served by app.py
├── frontend/               # React (Vite + Tailwind CSS) source project
│   ├── src/App.jsx
│   ├── package.json
│   └── vite.config.js
├── lambda_function.py      # AWS Lambda API handler, JWT/bcrypt, S3 pre-sign, NLP & Chatbot
├── app.py                  # Local / EC2 Flask runner & CLI (check-aws, create-admin)
├── template.yaml           # AWS SAM serverless deployment template
├── iam-policy.json         # Least-privilege IAM policy template
├── requirements.txt
├── .env.example
├── .gitignore
└── README.md
```

## Quick Start (Local Mode — Same as TalentAI)

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Update `.env` with `JWT_SECRET_KEY`, `AWS_REGION`, and `S3_BUCKET_NAME` (and make sure your S3 bucket CORS allows `PUT` from `http://127.0.0.1:5000` or `*`). Then run:

```powershell
python -m flask --app app check-aws
python app.py
```

Open **http://127.0.0.1:5000**.

## Serverless Deployment (AWS SAM)

```bash
sam build
sam deploy --guided
```

Provide `JwtSecretKey` (min 16 characters) and `AllowedOrigin` (`*` for lab testing or your frontend URL). After deploy, copy `ApiEndpointUrl` from SAM Outputs into `frontend/.env.local` (`VITE_API_BASE_URL=...`) if hosting `frontend/` separately.

## Troubleshooting

- **S3 Pre-Signed Upload Blocked by Browser (CORS error):** Ensure your S3 bucket has a CORS rule allowing `PUT`, `GET`, `HEAD` and `AllowedHeaders: ["*"]` (included automatically when deploying `template.yaml`).
- **401 Unauthorized:** Token expired or `JWT_SECRET_KEY` changed between restarts; log out and sign in again.
- **AccessDeniedException:** Check IAM permissions for S3, DynamoDB (`ResumeRanking_*` tables and GSIs), and CloudWatch Logs.
