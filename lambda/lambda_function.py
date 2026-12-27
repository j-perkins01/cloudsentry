import boto3, datetime, os
from botocore.exceptions import ClientError

TOPIC_ARN = os.environ["TOPIC_ARN"]                    # set when we create the function
ce  = boto3.client("ce", region_name="us-east-1")      # Cost Explorer only lives in us-east-1
sns = boto3.client("sns")                              # uses the function's region (us-east-2)
s3  = boto3.client("s3")                               # S3 bucket list is global
ec2 = boto3.client("ec2")                              # security groups + EBS are per-region (us-east-2)

def check_cost():
    today = datetime.date.today()
    start = today.replace(day=1)                       # 1st of this month
    end   = today + datetime.timedelta(days=1)         # End date is exclusive, so use tomorrow
    resp = ce.get_cost_and_usage(
        TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
        Granularity="MONTHLY",
        Metrics=["UnblendedCost"],
    )
    amount = float(resp["ResultsByTime"][0]["Total"]["UnblendedCost"]["Amount"])
    return f"Cost so far this month: ${amount:.2f}"

def check_s3():
    buckets = s3.list_buckets()["Buckets"]
    if not buckets:
        return "S3: no buckets found."
    risky = []
    for b in buckets:
        name = b["Name"]
        try:
            cfg = s3.get_public_access_block(Bucket=name)["PublicAccessBlockConfiguration"]
            if not all(cfg.values()):                  # all 4 switches must be ON
                risky.append(name)
        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchPublicAccessBlockConfiguration":
                risky.append(name)                     # no block set at all = risky
            else:
                raise
    if risky:
        return "S3 WARNING: Block Public Access is NOT fully on for: " + ", ".join(risky)
    return f"S3: all {len(buckets)} bucket(s) have Block Public Access fully on."

def check_security_groups():
    groups = ec2.describe_security_groups()["SecurityGroups"]
    open_rules = []
    for g in groups:
        for rule in g["IpPermissions"]:                # inbound rules only
            sources = [r["CidrIp"] for r in rule.get("IpRanges", [])] + \
                      [r["CidrIpv6"] for r in rule.get("Ipv6Ranges", [])]
            if "0.0.0.0/0" in sources or "::/0" in sources:   # open to the whole internet
                if rule["IpProtocol"] == "-1":
                    ports = "ALL traffic"
                elif rule["FromPort"] == rule["ToPort"]:
                    ports = f"port {rule['FromPort']}"
                else:
                    ports = f"ports {rule['FromPort']}-{rule['ToPort']}"
                open_rules.append(f"{g['GroupId']} ({g['GroupName']}): {ports}")
    if open_rules:
        return "SECURITY GROUP WARNING: open to the internet:\n  " + "\n  ".join(open_rules)
    return f"Security groups: none of {len(groups)} group(s) are open to the internet."

def check_ebs():
    vols = ec2.describe_volumes(
        Filters=[{"Name": "status", "Values": ["available"]}]   # "available" = NOT attached
    )["Volumes"]
    if not vols:
        return "EBS: no unattached volumes."
    lines, total = [], 0.0
    for v in vols:
        est = v["Size"] * 0.08                         # rough gp3 price: ~$0.08 per GB-month
        total += est
        lines.append(f"{v['VolumeId']}: {v['Size']} GB ({v['VolumeType']}), ~${est:.2f}/month")
    return (f"EBS WARNING: {len(vols)} unattached volume(s), ~${total:.2f}/month wasted:\n  "
            + "\n  ".join(lines))

def daily_report(event, context):                    # the 8am daily job (called by the router)
    report = "\n".join([check_cost(), check_s3(), check_security_groups(), check_ebs(), check_instances(), check_cloudtrail()])
    sns.publish(TopicArn=TOPIC_ARN, Subject="CloudSentry daily report", Message=ai_report(report))
    return {"report": report}

def check_instances():
    resp = ec2.describe_instances(
        Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    lines = []
    for r in resp["Reservations"]:                     # instances come grouped in "reservations"
        for i in r["Instances"]:
            name  = next((t["Value"] for t in i.get("Tags", []) if t["Key"] == "Name"), "no name")
            hours = (now - i["LaunchTime"]).total_seconds() / 3600
            lines.append(f"{i['InstanceId']} ({name}, {i['InstanceType']}): running {hours:.0f} hours")
    if not lines:
        return "EC2: no running instances."
    return f"EC2 NOTICE: {len(lines)} running instance(s), make sure you still need them:\n  " + "\n  ".join(lines)

import json

RISKY_EVENTS = {
    "us-east-1": ["ConsoleLogin", "CreateUser", "CreateAccessKey", "AttachUserPolicy",
                  "PutUserPolicy", "StopLogging", "DeleteTrail"],          # global/IAM events land here
    "us-east-2": ["AuthorizeSecurityGroupIngress", "DeleteSecurityGroup", "PutBucketPolicy",
                  "DeleteBucketPublicAccessBlock", "StopLogging", "DeleteTrail"],  # our workload region
}

def check_cloudtrail():
    start = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=24)
    findings = []
    for region, event_names in RISKY_EVENTS.items():
        ct = boto3.client("cloudtrail", region_name=region)
        for event_name in event_names:
            events = ct.lookup_events(
                LookupAttributes=[{"AttributeKey": "EventName", "AttributeValue": event_name}],
                StartTime=start, MaxResults=50,
            )["Events"]
            for e in events:
                detail = json.loads(e["CloudTrailEvent"])            # full event record (JSON text)
                who    = (detail.get("userIdentity") or {}).get("type", "?")
                label  = event_name
                if event_name == "ConsoleLogin":
                    failed = (detail.get("responseElements") or {}).get("ConsoleLogin") == "Failure"
                    if who != "Root" and not failed:
                        continue                                     # normal sign-in = fine
                    label = "ROOT sign-in" if who == "Root" else "FAILED sign-in"
                findings.append(f"{e['EventTime']:%b %d %H:%M} UTC  {label}  by {e.get('Username', who)}"
                                f"  from {detail.get('sourceIPAddress', '?')}  ({region})")
    if not findings:
        return "CloudTrail: no root sign-ins, failed sign-ins, or risky changes in the last 24 hours."
    return (f"CLOUDTRAIL WARNING: {len(findings)} event(s) in the last 24 hours to review:\n  "
            + "\n  ".join(findings))

bedrock = boto3.client("bedrock-runtime", region_name="us-east-1")   # Nova Micro runs in us-east-1

def ai_report(raw):
    prompt = ("You are CloudSentry, a friendly AWS account watchdog. "
              "Here are today's raw check results:\n\n" + raw + "\n\n"
              "Write a short daily email for a beginner. "
              "1) Start with a one-line overall status. "
              "2) List any issues ranked from highest to lowest risk, each with a simple fix. "
              "3) If everything is clean, say so in one line. "
              "Plain text only, no markdown, no subject line, under 150 words. Always mention the cost so far.")
    try:
        resp = bedrock.converse(
            modelId="amazon.nova-micro-v1:0",
            messages=[{"role": "user", "content": [{"text": prompt}]}],
            inferenceConfig={"maxTokens": 400, "temperature": 0.2})
        text = resp["output"]["message"]["content"][0]["text"]
        return text + "\n\n--- Raw check results ---\n" + raw
    except Exception as e:                                   # Bedrock down or blocked? still send the checks
        return "(AI summary unavailable: " + str(e) + ")\n\n" + raw

def incident_summary(event):
    alarm = event["alarmData"]
    details = json.dumps({
        "alarm": alarm.get("alarmName"),
        "new_state": alarm["state"].get("value"),
        "reason": alarm["state"].get("reason"),
        "time": alarm["state"].get("timestamp"),
        "metric": alarm.get("configuration", {}).get("metrics")}, default=str)
    prompt = ("You are CloudSentry, an AWS on-call helper. A CloudWatch alarm just fired:\n\n"
              + details + "\n\n"
              "Write a short incident summary for a beginner with three parts: "
              "What happened, Likely cause, What to check first (2-3 steps). "
              "Plain text only, no markdown, no subject line, under 120 words.")
    try:
        resp = bedrock.converse(
            modelId="amazon.nova-micro-v1:0",
            messages=[{"role": "user", "content": [{"text": prompt}]}],
            inferenceConfig={"maxTokens": 400, "temperature": 0.2})
        text = resp["output"]["message"]["content"][0]["text"]
        return text + "\n\n--- Raw alarm details ---\n" + details
    except Exception as e:
        return "(AI summary unavailable: " + str(e) + ")\n\n" + details

def lambda_handler(event, context):                    # Lambda calls THIS function (the router)
    if "alarmData" in event:                           # CloudWatch alarms send "alarmData"
        msg = incident_summary(event)
        subject = ("CloudSentry incident: " + event["alarmData"]["alarmName"])[:100]
        sns.publish(TopicArn=TOPIC_ARN, Subject=subject, Message=msg)
        return {"incident": msg}
    return daily_report(event, context)                # anything else = the 8am schedule
