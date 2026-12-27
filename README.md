# CloudSentry

CloudSentry is a small serverless tool that watches my AWS account for me. Every morning it checks my account for security and cost problems, has an AI model turn the results into a short plain-English report, and emails it to me. If something breaks, a CloudWatch alarm triggers it to send an incident summary that says what happened and what to check first.

I built it to get hands-on practice with AWS while studying for the Cloud Practitioner exam, and because I wanted something that actually runs every day instead of a tutorial I'd delete after.

## What it does

**Daily report (8am)**
1. EventBridge starts the Lambda function on a schedule
2. The Lambda runs 6 checks on the account (cost, S3, security groups, EBS, EC2, CloudTrail)
3. The results go to Amazon Bedrock (Nova Micro model), which writes a short summary: overall status first, then any issues ranked by risk with a simple fix for each
4. SNS emails me the AI summary with the raw check results underneath

**Incident summary (when an alarm fires)**
1. A CloudWatch alarm goes into ALARM (right now it watches the CloudSentry Lambda itself for errors)
2. The alarm calls the same Lambda
3. Bedrock writes a summary: what happened, the likely cause, and what to check first
4. SNS emails it to me

## Architecture

```mermaid
flowchart LR
    EB["EventBridge<br/>daily 8am"] --> L
    CW["CloudWatch alarm<br/>Lambda errors"] --> L
    L["Lambda<br/>cloudsentry-watchdog<br/>(Python 3.12)"]
    L -- "read-only checks" --> CHK["Cost Explorer<br/>S3<br/>EC2 / EBS / security groups<br/>CloudTrail"]
    L -- "check results" --> BR["Bedrock<br/>Nova Micro"]
    BR -- "plain-English report" --> L
    L --> SNS["SNS topic<br/>cloudsentry-alerts"] --> EM["Email"]
```

One Lambda handles both jobs. The handler looks at the incoming event: if it has `alarmData` in it, a CloudWatch alarm sent it and it writes an incident summary. Anything else is the daily schedule.

```
lambda_handler (router)
 ├── event has "alarmData"?  yes → incident_summary() → Bedrock → SNS
 └── no                           → daily_report()    → 6 checks → Bedrock → SNS
```

## The 6 checks

| Check | What it looks for | Why it matters |
|---|---|---|
| Cost | Spend so far this month (Cost Explorer) | Catch surprise charges early |
| S3 | Buckets without Block Public Access fully turned on | Public buckets are a common way data leaks |
| Security groups | Inbound rules open to `0.0.0.0/0` or `::/0` | Open ports are an easy target |
| EBS | Volumes that aren't attached to anything | You keep paying for them even when unused |
| EC2 | Instances that are running, and for how long | Forgotten instances run up the bill |
| CloudTrail | Root sign-ins, failed sign-ins, and risky changes in the last 24 hours (new users, access keys, policy changes, logging turned off, etc.) | Shows if someone is doing something they shouldn't |

## Example emails

Daily report:

![Daily report email](docs/images/daily-report-email.png)

Incident summary (from a test where I forced the alarm on):

![Incident email](docs/images/incident-email.png)

## AWS services used

| Service | What I used it for |
|---|---|
| AWS Lambda | Runs the Python code, no servers to manage |
| Amazon EventBridge | Daily schedule (`cron(0 13 * * ? *)`, 8am Eastern) |
| Amazon Bedrock | Nova Micro model writes the reports |
| Amazon SNS | Sends the emails |
| Amazon CloudWatch | Alarm on Lambda errors, plus the Lambda logs |
| AWS IAM | Role for the Lambda with only the permissions it needs |
| Cost Explorer, S3, EC2, CloudTrail | Where the checks get their data (read-only) |

## Security choices

- **Least privilege.** The Lambda's role can only read what the checks need, publish to one SNS topic, and call one Bedrock model in one region. The policy is in [`iam/lambda-permissions.json`](iam/lambda-permissions.json).
- **No access keys.** The Lambda gets temporary credentials from its IAM role. I log into the CLI with `aws login` instead of saving keys on my PC.
- **Bedrock locked to one model.** Even if the code had a bug, it couldn't call a more expensive model.
- **It fails safe.** If Bedrock is down or blocked, the email still goes out with the raw check results.
- **Only one alarm can trigger it.** The Lambda permission for CloudWatch is tied to the one alarm's ARN.

## Problems I ran into

These took the most time, and I learned the most from them.

**1. Most services were blocked when I started.**
My account was created through AWS's newer sign-up flow and ended up inside an AWS-managed Organization. Creating an SNS topic failed with an "explicit deny in a service control policy" error. I tested each service I needed and found Lambda, SNS, EventBridge and some EC2 calls were all blocked. After activating the account's advanced features, I could read the SCP and saw it only blocked those services in us-east-1 and us-west-2. **us-east-2 (Ohio) had no restrictions**, so I built everything there and left AWS's guardrails in place instead of deleting them.

**2. Some AWS services only work in one region.**
Cost Explorer only has an endpoint in us-east-1, and root sign-in events show up in CloudTrail in us-east-1, even though the rest of the project lives in us-east-2. In the code, those clients are pointed at us-east-1 on purpose. Bedrock is called in us-east-1 too, using the model ID directly instead of a cross-region profile, so the request doesn't route through a blocked region.

**3. Logging into the wrong account.**
After advanced features were turned on, I had three accounts (management, identity admin, and the CloudSentry account). One day `aws login` picked up a browser session for the management account as the root user. That's the wrong account, and root should never be used for daily work. The fix was signing in through the new AWS sign-in page with Google, picking the CloudSentry account, then running `aws login` again. Now I always check the account with `aws sts get-caller-identity` before doing anything.

**4. Small CLI things.**
- Some commands opened a pager and I'd get stuck at `(END)`. Adding `--no-cli-pager` fixed it.
- Pasting a whole Python file into the terminal broke once when the file got longer. I switched to appending new functions with `cat >> file << 'EOF'` and checking with `grep` before deploying.
- `zip` wasn't installed in WSL, so I used `python3 -m zipfile -c function.zip lambda_function.py`.

## Cost

Almost everything fits in the free tier (Lambda, EventBridge, SNS, one CloudWatch alarm). The two things that cost anything:
- Cost Explorer API: $0.01 per call, so about $0.30 a month for one call a day
- Bedrock Nova Micro: well under a cent per report

I have a $0 zero-spend budget and a $1 monthly budget that email me if anything changes.

To turn the daily report off: `aws events disable-rule --name cloudsentry-daily-8am`

## Project layout

```
cloudsentry/
├── lambda/lambda_function.py     # all the Lambda code (checks, AI report, incident summary, router)
├── iam/trust-policy.json         # lets Lambda assume the role
├── iam/lambda-permissions.json   # what the role is allowed to do (account ID removed)
└── docs/
    ├── build-log.md              # step by step notes and commands from the build
    └── images/                   # screenshots of the emails
```

## What I learned

- How Lambda, EventBridge, SNS and IAM roles connect to each other in a real setup
- Reading and troubleshooting service control policies, and why region matters
- Writing least-privilege IAM policies instead of giving everything full access
- Calling a foundation model from code with Bedrock's Converse API, and writing prompts that give consistent output
- Testing alarms safely with `set-alarm-state` instead of actually breaking something

## Ideas for later

- More alarms feeding the incident summary (billing alarm, EC2 CPU)
- Ask questions about the account in plain English
- Set CloudWatch log retention to 14 days so old logs don't pile up

Full build notes are in [`docs/build-log.md`](docs/build-log.md).
