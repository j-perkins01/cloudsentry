# CloudSentry build log

My notes from building CloudSentry, in the order I did things. I built it a step at a time over a few weeks, alongside studying for the AWS Cloud Practitioner exam. Account IDs are replaced with `ACCOUNT_ID`.

Everything was done from the AWS CLI in WSL (Ubuntu), in region **us-east-2**, unless it says otherwise.

---

## Step 1: Create the account (Nov 11)

- Made a new AWS account just for this project, on the Free plan with Basic support.
- The account was created through AWS's newer sign-up flow. It turned out to be a member account inside an AWS-managed Organization, which mattered later (see step 4).

## Step 2: Lock it down (Nov 11)

- Set up a **zero-spend budget** and a **$1 monthly budget** that email me.
- Installed AWS CLI v2 in WSL (needed `sudo apt install unzip` first).
- Logged in with `aws login` instead of creating access keys.
- Checked who I was logged in as:
  ```bash
  aws sts get-caller-identity
  ```

## Step 3: Make sure Bedrock works (Nov 16)

Listed the models I had access to, then sent a test message to Nova Micro:
```bash
aws bedrock-runtime converse --region us-east-1 --model-id amazon.nova-micro-v1:0 \
  --messages '[{"role":"user","content":[{"text":"Say hello in 5 words"}]}]' \
  --query 'output.message.content[0].text' --no-cli-pager
```
It answered, so Bedrock worked on the Free plan.

## Step 4: The basic watchdog (Nov 16 to Nov 24)

### Problem: services blocked by an SCP
Creating the SNS topic failed with `explicit deny in a service control policy`. I tested each service I needed one at a time:

| Service | us-east-1 |
|---|---|
| IAM, CloudWatch Logs, S3 list, CloudTrail lookup, Cost Explorer, Bedrock | OK |
| SNS, Lambda, EventBridge, EC2 describe calls | **Blocked** |

I activated the account's advanced features (this can't be undone), which gave me a management account where I could read the policy. The SCP was called `AdvancedModeRegionRestrictionSecurityControlPolicy`. It allowed only a short list of services in us-east-1 and us-west-2, allowed only Bedrock in every other region, and **didn't restrict us-east-2 at all**. So I moved the project to us-east-2 and left the SCP alone:
```bash
aws configure set region us-east-2
```

### SNS topic for the emails
```bash
aws sns create-topic --name cloudsentry-alerts
aws sns subscribe --topic-arn arn:aws:sns:us-east-2:ACCOUNT_ID:cloudsentry-alerts \
  --protocol email --notification-endpoint MY_EMAIL
# clicked the confirm link in the email, then sent a test:
aws sns publish --topic-arn arn:aws:sns:us-east-2:ACCOUNT_ID:cloudsentry-alerts --message "test"
```

### IAM role for the Lambda
- `trust.json` lets the Lambda service use the role (see `iam/trust-policy.json`)
- `checks.json` is the least-privilege permissions policy (see `iam/lambda-permissions.json`)
```bash
aws iam create-role --role-name cloudsentry-lambda-role --assume-role-policy-document file://trust.json
aws iam attach-role-policy --role-name cloudsentry-lambda-role \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
aws iam put-role-policy --role-name cloudsentry-lambda-role \
  --policy-name cloudsentry-checks --policy-document file://checks.json
```
`AWSLambdaBasicExecutionRole` lets the function write its logs to CloudWatch.

### The Lambda function
I started with only the cost check, made sure the email arrived, then added one check at a time: S3, security groups, EBS, EC2, CloudTrail.

Creating the function:
```bash
python3 -m zipfile -c function.zip lambda_function.py
aws lambda create-function --function-name cloudsentry-watchdog \
  --runtime python3.12 --handler lambda_function.lambda_handler \
  --role arn:aws:iam::ACCOUNT_ID:role/cloudsentry-lambda-role \
  --zip-file fileb://function.zip --timeout 30 \
  --environment "Variables={TOPIC_ARN=arn:aws:sns:us-east-2:ACCOUNT_ID:cloudsentry-alerts}"
```
I raised the timeout to 60 seconds later because the CloudTrail check makes 13 lookups.

**My deploy routine** after every code change:
```bash
python3 -m zipfile -c function.zip lambda_function.py
aws lambda update-function-code --function-name cloudsentry-watchdog --zip-file fileb://function.zip --query LastUpdateStatus --no-cli-pager
aws lambda wait function-updated --function-name cloudsentry-watchdog
aws lambda invoke --function-name cloudsentry-watchdog out.json --no-cli-pager
```

Notes from this part:
- Cost Explorer only works in us-east-1, so its client sets `region_name="us-east-1"`.
- The cost first showed `$-0.00` because of a tiny credit. It's harmless, so I left it.
- For the CloudTrail check, IAM and sign-in events are logged in us-east-1 and my resources are in us-east-2, so it checks both regions.
- When the file got longer, pasting the whole thing into the terminal broke. I started adding new functions to the end with `cat >> lambda_function.py << 'EOF'` and checking with `grep -n "def " lambda_function.py` before deploying.

### Daily schedule
```bash
aws events put-rule --name cloudsentry-daily-8am --schedule-expression "cron(0 13 * * ? *)"
aws lambda add-permission --function-name cloudsentry-watchdog --statement-id eventbridge-daily \
  --action lambda:InvokeFunction --principal events.amazonaws.com \
  --source-arn arn:aws:events:us-east-2:ACCOUNT_ID:rule/cloudsentry-daily-8am
aws events put-targets --rule cloudsentry-daily-8am \
  --targets "Id"="1","Arn"="arn:aws:lambda:us-east-2:ACCOUNT_ID:function:cloudsentry-watchdog"
```
The cron is in UTC. 13:00 UTC is 8am Eastern in winter (9am in summer). The first automatic email came the next morning, and it has come every day since.

## Step 5: AI report with Bedrock (Dec 27)

### Login problem first
`aws login` picked up the **management account as root** because my browser was signed in that way. Fix:
1. Signed out of the console
2. Signed in on the new AWS sign-in page with **Google**, then picked the CloudSentry account
3. Ran `aws login` again and said yes to overwrite
4. Checked the account with `aws sts get-caller-identity --query Account`

I also tried `aws configure sso` with IAM Identity Center, but it said "No AWS accounts are available to you" because Identity Center has no account assignments in this setup.

### Permission for Bedrock
Added one statement to the role's policy, locked to Nova Micro in us-east-1:
```json
{ "Sid": "AskBedrock", "Effect": "Allow", "Action": "bedrock:InvokeModel",
  "Resource": "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-micro-v1:0" }
```
```bash
aws iam put-role-policy --role-name cloudsentry-lambda-role --policy-name cloudsentry-checks --policy-document file://checks.json
```

### Code
Added `ai_report()`. It sends the raw check results to Nova Micro with instructions (status line first, issues ranked by risk with fixes, plain text, under 150 words). Settings:
- `temperature 0.2` keeps the answers consistent instead of creative
- `maxTokens 400` caps the length, which also caps the cost
- If the Bedrock call fails, the email still goes out with the raw results

The first AI email worked, but the model added its own "Subject:" line and skipped the cost. I fixed both in the prompt.

## Step 6: Incident summaries (Dec 27)

- Renamed the old handler to `daily_report()`.
- Added `incident_summary()`, which sends the alarm details to Nova Micro and asks for: what happened, likely cause, what to check first.
- Added a new `lambda_handler()` that acts as a router. CloudWatch alarm events contain `alarmData`, so that's how it tells the two jobs apart.

Let CloudWatch alarms call the function, then created an alarm on the function's own errors:
```bash
aws lambda add-permission --function-name cloudsentry-watchdog --statement-id cloudwatch-alarm \
  --action lambda:InvokeFunction --principal lambda.alarms.cloudwatch.amazonaws.com \
  --source-arn arn:aws:cloudwatch:us-east-2:ACCOUNT_ID:alarm:cloudsentry-watchdog-errors

aws cloudwatch put-metric-alarm --alarm-name cloudsentry-watchdog-errors \
  --namespace AWS/Lambda --metric-name Errors \
  --dimensions Name=FunctionName,Value=cloudsentry-watchdog \
  --statistic Sum --period 300 --evaluation-periods 1 --threshold 1 \
  --comparison-operator GreaterThanOrEqualToThreshold --treat-missing-data notBreaching \
  --alarm-actions arn:aws:lambda:us-east-2:ACCOUNT_ID:function:cloudsentry-watchdog
```

Tested it without breaking anything by forcing the alarm on:
```bash
aws cloudwatch set-alarm-state --alarm-name cloudsentry-watchdog-errors \
  --state-value ALARM --state-reason "Test: pretending the watchdog Lambda crashed"
```
The incident email came within a minute. The alarm goes back to OK on its own at the next check.

## Step 7: GitHub (Dec 27)

Put the code, IAM policies, screenshots and these notes on GitHub. Account IDs and my email are removed.

---

## Quick reference

| Task | Command |
|---|---|
| Who am I logged in as? | `aws sts get-caller-identity --no-cli-pager` |
| Run the daily report now | `aws lambda invoke --function-name cloudsentry-watchdog out.json --no-cli-pager` |
| Test the incident email | `aws cloudwatch set-alarm-state --alarm-name cloudsentry-watchdog-errors --state-value ALARM --state-reason "test"` |
| Turn the daily report off | `aws events disable-rule --name cloudsentry-daily-8am` |
| Turn it back on | `aws events enable-rule --name cloudsentry-daily-8am` |
| Read the Lambda logs | `aws logs tail /aws/lambda/cloudsentry-watchdog --since 1h` |
