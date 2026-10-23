import docker
import os
import secrets
import shutil
from pathlib import Path
import argparse
import docker
import docker.errors
import tempfile
import threading
import time

AGENT_FOLDERS = "AGENT_RUNS"


def image_exists(client, image_name):
    try:
        client.images.get(image_name)
        return True
    except docker.errors.ImageNotFound:
        return False


def setup_and_launch(
    task_text: str,
    kb_folder: str = None,
    system_prompt_file: str = None,
    image_name: str = "agent-python:3.12",  # Changed default to custom permanent tag
):
    client = docker.from_env()

    # 1. Check/build image [1][2]
    if not image_exists(client, image_name):
        print(f"[+] Image '{image_name}' not found, building permanent image...")
        dockerfile_content = """
FROM python:3.12-slim

# Set environment variables
ENV DISPLAY=:99
ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    zip unzip gzip bzip2 xz-utils tar file less tree procps psmisc lsof iproute2 \
    iputils-ping dnsutils curl wget netcat-openbsd nmap openssh-client sshpass \
    tigervnc-viewer vim nano ca-certificates git tmux screen tesseract-ocr \
    nodejs npm imagemagick\
    libnspr4 libnss3 libgbm1 libasound2 libatk1.0-0 libatk-bridge2.0-0 \
    libcups2 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxext6 \
    libxfixes3 libxrandr2 libpango-1.0-0 libcairo2 libasound2 \
    xvfb xauth dbus-x11 x11-apps \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
    docker openai rich requests json_repair pdfplumber \
    fpdf2 pyautogui playwright pytesseract pillow openpyxl selenium webdriver-manager \
    duckduckgo-search httpx beautifulsoup4 html2text

RUN playwright install chromium --with-deps && \
    npm install -g agent-browser && \
    agent-browser install

RUN mkdir -p /agent_workspace /usr/local/lib/node_modules/agent-browser/skills/agent-browser

WORKDIR /agent_workspace
# To use this, remember to start Xvfb in your entrypoint or script:
# Xvfb :99 -screen 0 1024x768x24 &

"""

        #  libnspr4 libnss3 libgbm1 libasound2 libatk1.0-0 libatk-bridge2.0-0
        #  libcups2 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxext6 libxfixes3
        #  libxrandr2

        # Temp dir for build context (avoids host_path pollution)
        with tempfile.TemporaryDirectory() as temp_dir:
            df_path = Path(temp_dir) / "Dockerfile.agent"
            df_path.write_text(dockerfile_content)
            image, _ = client.images.build(
                path=str(temp_dir),
                dockerfile="Dockerfile.agent",
                tag=image_name,
                rm=True,  # Remove intermediate layers
                pull=True,  # Pull fresh base
            )
        print(f"[+] Permanent image '{image_name}' built.")

    # 2. Generate unique ID and paths
    unique_id = secrets.token_hex(8)
    agent_name = f"/agent_{unique_id}"
    folder_name = f"./{AGENT_FOLDERS}{agent_name}"
    host_path = Path(os.getcwd()) / folder_name
    print(folder_name)
    print(host_path)

    host_path.mkdir(parents=True, exist_ok=True)

    # 3-5. (Unchanged: copy files, KB, task.md, system prompt)
    required_paths = ["wrapper.py", "simple_robust_tools.py", "SKILLS"]
    print(f"[*] Initializing workspace at: {host_path}")

    for name in required_paths:
        src = Path(name)
        dst = host_path / name

        if not src.exists():
            print(f"[!] Warning: {name} not found in current directory.")
            continue

        if src.is_dir():  # copy a directory recursively
            # If the destination already exists, remove it first (optional)
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
            print(f"[+] Copied folder {name} → {dst}")
        else:  # copy a regular file
            shutil.copy2(src, dst)

    if kb_folder:
        kb_source = Path(kb_folder)
        if kb_source.exists() and kb_source.is_dir():
            kb_dest = host_path / "kb"
            shutil.copytree(kb_source, kb_dest)
            print(f"[+] Copied Knowledge Base from '{kb_folder}' to /agent_workspace/kb")
        else:
            print(f"[!] Warning: KB folder '{kb_folder}' not found.")

    task_md_path = host_path / "task.md"
    task_md_path.write_text(f"# Task Assignment\n\n{task_text}")

    if system_prompt_file:
        shutil.copy(system_prompt_file, host_path / "custom_system_prompt.txt")
        print(f"[+] Custom system prompt injected.")

    print(f"[+] Workspace ready. Launching container...")

    # 6. Launch (no pip now)
    container = client.containers.run(
        image=image_name,
        name=agent_name,
        command=["python3", "/agent_workspace/wrapper.py"],  # Deps pre-installed
        volumes={str(host_path): {"bind": "/agent_workspace", "mode": "rw"}},
        working_dir="/agent_workspace",
        network="ai",
        detach=True,
        tty=True,
    )

    print(f"[+] Container {agent_name} is running.")
    print(f"[+] Logs are being written to {host_path}/session_log.txt")
    return agent_name


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Launch Research Agent")
    parser.add_argument("--task", type=str, help="The task string", required=True)
    parser.add_argument("--kb", type=str, help="Path to local Knowledge Base folder", default=None)
    parser.add_argument("--system", type=str, help="Path to custom system prompt file", default=None)

    args = parser.parse_args()

    # Example usage:
    # python3 orchastrator.py --task "Analyze the KB folder" --kb ./my_knowledge_base

    agent_name = setup_and_launch(task_text=args.task, kb_folder=args.kb, system_prompt_file=args.system)
    folder_name = f"./{AGENT_FOLDERS}{agent_name}"

    if agent_name:
        print(f"Follow logs: docker logs -f {agent_name}")
        IncPath = f"{folder_name}/INCOMING_MESSAGE.md"
        print(IncPath)
        os.system(f"docker logs -f {agent_name} &")

        while True:
            try:
                s = input(f"Any Redirection Signal to the {agent_name}?\n:")
                if s != "":
                    # Changed "+w" to "w" (or use "w+" if you need to read as well)
                    with open(IncPath, "w") as file:
                        file.write(s)
            except KeyboardInterrupt:
                print("\nExiting...")
                break
            except Exception as e:
                print(f"Error: {e}")
