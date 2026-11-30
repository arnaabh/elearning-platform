# EduCloud — Cloud-Based E-Learning Resource Management Platform

**Project Topic No. 11 (Cloud Computing)**

A basic educational platform where **teachers upload study materials** and **students access and download them**.
Materials are organised by **subject and topic**, with separate **teacher** and **student** interfaces.

| Requirement in the topic | How this project covers it |
|---|---|
| Ubuntu on VirtualBox for development | Flask app runs on Ubuntu inside a VirtualBox VM |
| Amazon S3 to store educational resources | Uploaded files go to an S3 bucket (`S3_BUCKET` env variable) |
| Teachers upload, students download | Role-based accounts, upload / download / delete |
| Organised by subjects and topics | Subject → Topic → Material hierarchy, search and subject filter |
| Separate teacher and student interfaces | `/teacher` (teacher only) and `/student` (student only) |
| Software as a Service (SaaS) | Web app used through a browser, hosted on a cloud server (EC2) |
| Cloud storage | Amazon S3 object storage with temporary signed download links |
| Collaborative resource sharing | One shared library that many teachers add to and many students read |

## Tech stack

Python 3 · Flask · SQLite (users, subjects, material metadata) · Amazon S3 via boto3 (file storage) · HTML/CSS/Jinja templates · gunicorn (production server)

## Project structure

```
elearning-platform/
├── app.py              # Flask backend: auth, roles, upload/download, S3 + local storage
├── requirements.txt
├── templates/
│   ├── base.html       # layout, navbar, flash messages, storage badge
│   ├── index.html      # landing page
│   ├── login.html
│   ├── register.html   # choose Teacher or Student
│   ├── teacher.html    # teacher panel: upload, add subject, manage files
│   ├── student.html    # student library: search, subject filter, download
│   └── errors.html
└── static/
    └── style.css
```

## 1. Run on Ubuntu (VirtualBox VM)

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip

cd elearning-platform
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

python3 app.py
```

Open **http://localhost:5000** in the VM's browser. Without `S3_BUCKET` set, files are saved in the `uploads/` folder,
and the footer shows **Local disk storage**.

**Open it from your host computer:** VirtualBox → VM Settings → Network → Adapter 1 (NAT) → Advanced →
Port Forwarding → add a rule: Host Port `5000`, Guest Port `5000`. Then browse to `http://localhost:5000` on the host.
(Alternatively use a *Bridged Adapter* and open `http://<VM-IP>:5000`.)

## 2. Store files in Amazon S3

1. **Create a bucket:** AWS Console → S3 → *Create bucket* → unique name (e.g. `educloud-materials-yourname`),
   region `ap-south-1` (Mumbai). Keep **Block all public access = ON**. Files are served through temporary signed links.
2. **Create an IAM policy** (replace the bucket name):

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Effect": "Allow",
       "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
       "Resource": "arn:aws:s3:::YOUR-BUCKET-NAME/*"
     }]
   }
   ```
3. **Give the app credentials.**
   - On the VirtualBox VM: create an IAM user with that policy, then `aws configure`
     (or `export AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=...`).
   - On EC2: attach an **IAM role** with that policy to the instance (no keys needed).
4. **Start the app with the bucket name:**

   ```bash
   export S3_BUCKET=YOUR-BUCKET-NAME
   export AWS_REGION=ap-south-1
   python3 app.py
   ```

   The footer now shows **AWS S3 bucket: YOUR-BUCKET-NAME**. Upload a file as a teacher and you will see it under
   `materials/` in the S3 console.

## 3. Deploy on Amazon EC2

1. Launch an **Ubuntu 22.04/24.04** instance (t2.micro or t3.micro) and download the key pair.
2. Security group inbound rules: **SSH (22)** from your IP, **Custom TCP 5000** from anywhere (or HTTP 80 behind nginx).
3. Attach the S3 IAM role (Actions → Security → Modify IAM role).
4. Copy the project and run it:

   ```bash
   scp -i key.pem -r elearning-platform ubuntu@<EC2-PUBLIC-IP>:~
   ssh -i key.pem ubuntu@<EC2-PUBLIC-IP>

   sudo apt update && sudo apt install -y python3-venv python3-pip
   cd elearning-platform
   python3 -m venv venv && source venv/bin/activate
   pip install -r requirements.txt

   export S3_BUCKET=YOUR-BUCKET-NAME
   export AWS_REGION=ap-south-1
   export SECRET_KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))")
   nohup gunicorn -w 2 -b 0.0.0.0:5000 app:app > app.log 2>&1 &
   ```
5. Open **http://\<EC2-PUBLIC-IP\>:5000** from any device.

## Configuration (environment variables)

| Variable | Default | Purpose |
|---|---|---|
| `S3_BUCKET` | *(empty)* | Set to use Amazon S3; empty = local `uploads/` folder |
| `AWS_REGION` | `ap-south-1` | Region of the bucket |
| `SECRET_KEY` | built-in dev value | Session signing key — **set your own when deploying** |
| `TEACHER_CODE` | *(empty)* | If set, teachers must enter this code at sign-up (stops students from self-registering as teachers) |
| `PORT` | `5000` | Port for `python3 app.py` |
| `DB_PATH` / `UPLOAD_DIR` | `./elearning.db` / `./uploads` | Where the database and local files live |

## Suggested demo flow

1. Sign up as a **Teacher** → add a subject if needed → upload a PDF with a subject and topic.
2. Show the file in the **S3 console** (proves cloud storage).
3. Log out → sign up as a **Student** → browse by subject, search, download the file.
4. Try opening `/teacher` as the student → access denied (separate interfaces).
5. Log in as the teacher again → download count has increased → delete the file.

## Notes

- Passwords are stored hashed; forms use CSRF tokens; only teachers can upload/delete (and only their own files).
- Allowed file types: pdf, doc, docx, ppt, pptx, xls, xlsx, txt, md, csv, png, jpg, jpeg, zip, mp4 (max 25 MB).
- `GET /health` returns a small JSON status — handy for checking the deployment.
