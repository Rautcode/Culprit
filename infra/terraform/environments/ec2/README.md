# Live web app on one EC2 instance

```
browser ──HTTPS──> Nginx ──127.0.0.1:3000 or :3001──> container (image from ECR)
GitHub Actions ──OIDC──> ECR push, then SSM document `culprit-deploy` on the server
```

| Part | Where |
|---|---|
| Spend alert (its own state) | `../budget` |
| VPC, security group, EC2, ECR, S3 | `main.tf` |
| Server role, GitHub role, deploy document | `iam.tf` |
| Logs, alarms, dashboard | `observability.tf` |
| Uptime check, from outside AWS | `.github/workflows/uptime.yml` |
| What runs on the server | `infra/ec2/` |
| Release | `.github/workflows/deploy.yml` |

**This bills your account:** one t3.micro, 20 GB of disk and one public IPv4
address. Expect somewhere around $12-15 for a full month; check current
`ap-south-1` prices. There is no NAT gateway or load balancer.

## 1. Go live

Use [AWS CloudShell](https://console.aws.amazon.com/cloudshell) in
`ap-south-1`: it is already signed in as you, so no access key is created or
copied anywhere. Sign in as an admin, not root (in the new AWS experience, your
usual sign-in).

```bash
curl -fsSLo /tmp/tf.zip https://releases.hashicorp.com/terraform/1.10.3/terraform_1.10.3_linux_amd64.zip
mkdir -p ~/bin && unzip -o /tmp/tf.zip terraform -d ~/bin && export PATH=$HOME/bin:$PATH
git clone https://github.com/Rautcode/Culprit && cd Culprit/infra/terraform/environments
export TF_VAR_alert_email=you@example.com
export TF_PLUGIN_CACHE_DIR=/tmp/tf-plugins && mkdir -p $TF_PLUGIN_CACHE_DIR
```

CloudShell's home directory is 1 GB and `/tmp` is wiped between sessions, so
the large provider download goes in `/tmp`. In a new session, repeat the two
`export` lines and `mkdir`, then run `terraform init` again. The state files
stay in this directory: **don't delete it before the teardown.**

**Budget first:**

```bash
terraform -chdir=budget init && terraform -chdir=budget apply
```

**Then the site:**

```bash
terraform -chdir=ec2 init && terraform -chdir=ec2 apply
```

Confirm the "AWS Notification" email (`culprit-alarms`), or alarms go nowhere.
`culprit-backup` and `culprit-certificate` may fire until the first release and settle after it. If apply fails with
`EntityAlreadyExists` on the OIDC provider, your account already has one; import it:

```bash
terraform -chdir=ec2 import aws_iam_openid_connect_provider.github "arn:aws:iam::$(aws sts get-caller-identity --query Account --output text):oidc-provider/token.actions.githubusercontent.com"
```

**Connect GitHub.** In the repository, Settings > Secrets and variables >
Actions > Variables, add:

| Variable | Value |
|---|---|
| `AWS_ROLE_ARN` | `terraform -chdir=ec2 output -raw github_deploy_role_arn` |
| `SITE_URL` | `terraform -chdir=ec2 output -raw url` |

**First release:** Actions > deploy > Run workflow, version left empty. Until
it finishes the site answers 502: Nginx is up with nothing behind it, and the
`uptime` workflow fails. After
this, every push to `main` that passes CI deploys itself.

## 2. Operate

Open a shell on the server (no SSH, no open port):

```bash
aws ssm start-session --target "$(terraform -chdir=ec2 output -raw instance_id)"
```

| Task | Command |
|---|---|
| Follow all logs | `aws logs tail /culprit/web --follow` |
| Roll back | Actions > deploy > version `rollback`, or `sudo culprit-deploy rollback` on the server |
| Deploy an older version | Same workflow, with its 12-character commit SHA |
| First-boot log | `sudo less /var/log/cloud-init-output.log` |
| List backups | `aws s3 ls s3://culprit-backup-<account-id>/backups/` |

The app keeps no data, so backups hold what a rebuilt server can't recreate:
the TLS certificate and the current and previous version. They are taken daily
and after each deploy, and a replaced server restores the latest one by itself.
To test that: `terraform -chdir=ec2 apply -replace=aws_instance.web`.

### Monitoring

Open the dashboard with `terraform -chdir=ec2 output -raw dashboard`: traffic,
errors, response time, CPU, memory, disk and the latest Nginx errors.

| Alarm email | Means | Start with |
|---|---|---|
| GitHub: `uptime` run failed | Can't be opened from the internet | 3.1, then 3.2 |
| `culprit-http-5xx` | 5+ server errors in 5 minutes | 3.2 |
| `culprit-disk` | Disk over 80% | 3.4 |
| `culprit-memory` | Over 90% for 10 minutes | `docker stats`; restart or roll back |
| `culprit-instance-status` | EC2 itself is unhealthy | Stop and start the instance |
| `culprit-certificate` | Expires within 14 days, or still self-signed | `sudo culprit-cert` and read its error |
| `culprit-backup` | No backup for two days | `sudo culprit-backup` and read its error |

Prove the emails arrive before you rely on them. This fakes one alarm, which
clears itself at the next evaluation:

```bash
aws cloudwatch set-alarm-state --alarm-name culprit-disk --state-value ALARM --state-reason "testing email"
```

`uptime` runs about every 10 minutes from GitHub, sometimes late, and emails on
every failed run whoever last changed its schedule. If no email comes, check
GitHub > Settings > Notifications > Actions. GitHub pauses it after 60 days
without a commit; re-enable it on the Actions page.

Not covered: errors inside a page that still returns 200, and errors in the
visitor's browser.

## 3. Five failures: break, diagnose, fix

Run these after the site is live. The first two also fail the
`uptime` workflow; run it by hand from the Actions page to see it at once. `ID` and `URL` below are:

```bash
ID=$(terraform -chdir=ec2 output -raw instance_id); URL=$(terraform -chdir=ec2 output -raw url)
```

### 3.1 Site doesn't open

The error tells you how far the request got:

| `curl -v $URL` says | SSM session | Cause |
|---|---|---|
| Timeout | Works | Security group: inbound dropped, outbound fine |
| Timeout | Also fails | Route table: the server has no path to the internet at all |
| Connection refused | Works | Packets arrive, nothing listens: Nginx is down |
| 502 | Works | Nginx is fine; see 3.2 |

**Security group**

```bash
SG=$(aws ec2 describe-security-groups --filters Name=group-name,Values=culprit-web --query 'SecurityGroups[0].GroupId' --output text)
aws ec2 revoke-security-group-ingress --group-id $SG --protocol tcp --port 443 --cidr 0.0.0.0/0
```

**Route table**

```bash
RT=$(aws ec2 describe-route-tables --filters Name=tag:Name,Values=culprit-public --query 'RouteTables[0].RouteTableId' --output text)
aws ec2 delete-route --route-table-id $RT --destination-cidr-block 0.0.0.0/0
```

**Nginx** (on the server): `sudo systemctl stop nginx`, and later
`sudo nginx -t && sudo systemctl start nginx`.

Fix the first two with `terraform -chdir=ec2 plan`, which shows exactly what
drifted, then `apply`. Don't repair by hand in the console.

### 3.2 502 Bad Gateway

502 means Nginx answered but its upstream didn't. On the server:

```bash
sudo docker ps -a                              # is a culprit-300x container Up?
cat /etc/nginx/culprit-upstream.conf           # which port does Nginx use?
sudo tail /var/log/nginx/error.log             # "connect() failed (111...) upstream: ...:PORT"
curl -sI http://127.0.0.1:3000/incidents       # does the app answer directly? (or 3001)
```

| Break it | What you see | Fix |
|---|---|---|
| `sudo docker stop culprit-3000` (or 3001) | Container `Exited` | `docker logs` for the reason, then `docker start` |
| `echo 'server 127.0.0.1:3999;' \| sudo tee /etc/nginx/culprit-upstream.conf; sudo nginx -s reload` | Container `Up`, ports don't match | Put the right port back, `sudo nginx -s reload` |

Refresh the page a few times while broken: the `culprit-http-5xx` alarm emails.

### 3.3 AccessDenied

Take away the server's permission to pull images, in a copy of its policy:

```bash
aws iam get-role-policy --role-name culprit-web --policy-name web --query PolicyDocument > /tmp/p.json
jq '.Statement |= map(select(.Sid != "EcrPull"))' /tmp/p.json > /tmp/broken.json
aws iam put-role-policy --role-name culprit-web --policy-name web --policy-document file:///tmp/broken.json
```

Give IAM a minute, then deploy a new commit. The error names everything:

```
User: arn:aws:sts::…:assumed-role/culprit-web/i-…   WHO   (which policy to open)
is not authorized to perform: ecr:BatchGetImage     WHAT  (the missing Action)
on resource: arn:aws:ecr:…:repository/culprit-web   WHERE (the missing Resource)
because no identity-based policy allows…            WHY   (missing Allow, or an explicit Deny)
```

Add only that action on only that resource, never `*`. Here, `terraform apply`
restores it. Rollback still works while this is broken, because the previous
image is already on the server.

If GitHub's login step says `Not authorized to perform:
sts:AssumeRoleWithWebIdentity`, the *trust* policy is refusing: the token's
`sub` doesn't equal `github_oidc_subject`. Running from a branch other than
`main` does this by design. CloudTrail's `AssumeRoleWithWebIdentity` event
shows the subject GitHub sent.

### 3.4 Disk full

```bash
sudo fallocate -l 16G /var/tmp/filler
```

The `culprit-disk` alarm fires at 80%. Find what filled it:

```bash
df -h /                                                   # how full
sudo du -xh / --max-depth=2 2>/dev/null | sort -h | tail  # which directory
sudo docker system df                                     # images, containers, cache
sudo lsof +L1                                             # deleted files still held open
df -i /                                                   # free space but still "full": out of inodes
```

If `df` says full but `du` can't find it, a process holds a deleted file:
restart that process. Fix this drill with `sudo rm /var/tmp/filler`.

What stops it recurring here: each deploy deletes every image except the live
one and its rollback target, container logs go to CloudWatch instead of growing
on disk, Nginx logs rotate daily, ECR keeps 10 images, and the alarm fires
before 100%.

### 3.5 Bad deploy

A release that crashes or listens on the wrong port never gets traffic: the
deploy fails its health check and the old container keeps serving. Rollback is
for a release that starts fine but is wrong. Merge a visible mistake, such as a
wrong heading, let it deploy, then run the workflow with version `rollback`.

Restore service first, then fix the code: **revert the commit before the next
merge**, or the next deploy ships the same bug again.

### Practise without AWS

`infra/ec2/drills.sh` runs 3.2, 3.5 and the Nginx case against the real deploy
script and Nginx config. CI runs it on every push.

## 4. Teardown

```bash
terraform -chdir=ec2 destroy
```

Remove the `AWS_ROLE_ARN` and `SITE_URL` variables in GitHub, so releases and
the uptime check go back to skipping.
Check nothing is left; this should print nothing (recently deleted resources
can linger in the list for a while):

```bash
aws resourcegroupstaggingapi get-resources --tag-filters Key=Project,Values=culprit --query 'ResourceTagMappingList[].ResourceARN' --output text
```

Keep the budget until the next bill confirms zero, then
`terraform -chdir=budget destroy`.
