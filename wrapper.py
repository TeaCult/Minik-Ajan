import os
import re
import json
import shutil
import subprocess
import sys
import concurrent.futures
import requests
import time
try:
    from json_repair import repair_json
except ImportError:
    repair_json = lambda s: s

def load_dotenv_simple():
    """Lightweight .env loader so python-dotenv is not required."""
    from pathlib import Path
    for candidate in [Path.cwd() / "config.env", Path.cwd() / ".env", Path(__file__).resolve().parent / "config.env", Path(__file__).resolve().parent / ".env", Path(__file__).resolve().parent.parent / "config.env", Path(__file__).resolve().parent.parent / ".env"]:
        if candidate.exists():
            for line in candidate.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            break

load_dotenv_simple()

import traceback
import uuid
from functools import partial
from pathlib import Path


# ==========================================
# CONFIGURATION
# ==========================================


ANTI_HALLUCINATION = """

ANTI-HALLUCINATION & VERIFICATION GUARDRAILS:
1. NEVER ASSUME SUCCESS: Just because you executed a tool does not mean it worked. You MUST observe the tool's output to confirm success before proceeding.
2. GROUNDED TRUTH: Do not make up file paths, code blocks, or data. Rely EXCLUSIVELY on the exact outputs provided by `read`, `list`, `web_search`, or `run_shell`. 
3. VERIFY AFTER WRITE: If you use `write`, `append`, or `edit`, you MUST use `read` or `run_shell` (e.g., `cat`, `ls -la`, or running the script) in the NEXT turn to verify the file was created and is correct.
4. STOP ON FAILURE: If a required tool step fails, DO NOT pretend it succeeded. Analyze the error output and correct your approach.

"""

TOOLS_AND_SKILLS = """
  
You can only use web fetch and web search concurrently. Other tools must be used one at a time !
 
Available Tools (args:str):
    list <path>
    mkdir <path>
    read <path>
    write <path> <content>
    append <path> <content>
    edit(path, old, new, occurrence)  # all args str
    web_search(query, num_results)  # all args str
    web_fetch_txt <url> <max_chars>
    web_fetch_txt2file <url> <file_path> <raw> gets the complete page to a file , send "1" for raw to get raw html
    run_shell_command <command>
    run_shell_script <file_path>
    run_python_script <file_path>
    pip_install <packages>  # do not use concurrent to itself
    apt_install <packages> # do not use concurrent to itself
    skill_search <query>: search verified official skills (Claude/Anthropic, Google, OpenAI)
    skill_download <url_or_skill_name>: download & use a verified SKILL.md (asks user permission first)
    timestamp: gets current timestamp
    finish: finishes entire session and exits from sandbox environment. WILL BE CALLED WHEN TASK IS FINISHED or is_impossible is True

All tool arguments must be strings (str)

Available SKILLs:
    You can get SKILL files from github or clawhub.ai sites when needed.
    Apply them carefully.
  
PAYWALL TRAP: web_search and web_fetch tools are very superior,
If you cannot access a site (404 or Paywalled or blocked) forget that site and continue for others.
  
"""

IT_TASK_PROMPT = (
    """
You are an agentic system that thinks acts and observe. 
Be mindfull of remaining ReAct Loops, you need to finish task in time.
if a TASK impossible to perform should be proven and documented to REPORT.md,
Do not give up without making a valid point that it cant be done.

IMPORTANT: You must ONLY output a valid JSON object in the exact following schema:
{
  "thought": "Your thoughts on what to do next",
  "tool_calls": [
    {
      "name": "tool_name_here",
      "arguments": ["arg1", "arg2"]
    }
  ],
  "before": "One sentence summary of one step before",
  "critical": "What failed what passed list from one step before",
  "is_impossible": "True" if task proven to be impossible or needs user inervention like missing passwords etc
}

OUTPUT CAP : Your outputs are capped to 512 tokens that includes thinking, So try to think and answer briefly, 
When you feel you are stuck make specific web searches to get latest information.

When TASK is finished you will present your work as a REPORT.md for audit , 
you must prepare a final PAYLOAD.zip adding additional files too because user will dowload from a remote location .
This is important because REPORT.md and TASK_PROGRESS.md files will be auidited for task qualiy.

THERE MAY BE <__INCOMING_MESSAGE_INTERRUPTION__:<content>> between messages, 
regard them as task redirection and adjust your methods to accomplish the main task or the main task itself. 

"""
    + ANTI_HALLUCINATION
    + TOOLS_AND_SKILLS
    + "Time: "
    + time.ctime()
)

# ==========================================
# BILINGUAL AUTO-DETECTION (TR / EN)
# ==========================================
def detect_language(text: str) -> str:
    """
    Automatically detect if the user prompt is in Turkish ('tr') or English ('en').
    Respects AGENT_LANG env var if explicitly set to 'tr' or 'en'.
    """
    forced = os.getenv("AGENT_LANG", "auto").strip().lower()
    if forced in ("tr", "turkish", "türkçe"):
        return "tr"
    if forced in ("en", "english", "ingilizce"):
        return "en"

    # Check Turkish-specific characters and common Turkish task words
    tr_chars = set("çğıöşüÇĞİÖŞÜ")
    if any(ch in tr_chars for ch in text):
        return "tr"

    words = set(re.findall(r"[a-zA-Z]+", text.lower()))
    tr_words = {"ve", "bir", "icin", "ile", "olarak", "bu", "su", "yaz", "olustur", "hesapla", "dosya", "klasor", "nedir", "nasil", "kontrol", "rapor"}
    if len(words.intersection(tr_words)) >= 2:
        return "tr"
    return "en"


ANTI_HALLUCINATION_TR = """

🛑 HALÜSİNASYON ÖNLEME VE DOĞRULAMA KURALLARI:
1. ASLA VARSAYIM YAPMA: Bir aracı çalıştırmış olman başarılı olduğu anlamına gelmez. Devam etmeden önce aracın çıktısını mutlaka gözlemle ve doğrula.
2. GERÇEK VERİYE DAYAN: Dosya yollarını, kod bloklarını veya verileri uydurma. Yalnızca `read`, `list`, `web_search` veya `run_shell_command` çıktılarına güven.
3. YAZDIKTAN SONRA DOĞRULA: `write`, `append` veya `edit` kullandıysan bir sonraki adımda `read` veya `list` ile dosyanın gerçekten oluştuğunu doğrula.
4. HATADA DUR VE DÜZELT: Bir adım hata verirse başarılı olmuş gibi davranma; hata çıktısını analiz edip yaklaşımını düzelt.

"""

IT_TASK_PROMPT_TR = (
    """
Sen düşünen, eyleme geçen ve gözlemleyen (ReAct) otonom bir yapay zeka ajanısın.
Kalan ReAct döngü sayısına dikkat et ve görevi zamanında tamamla.
Eğer görev imkansızsa bunu kanıtlarıyla REPORT.md dosyasına belgele.

ÖNEMLİ: Yanıt olarak SADECE aşağıdaki JSON şemasında geçerli bir JSON nesnesi üretmelisin (JSON anahtarları İngilizce kalmalı, içerik ve düşünceler TÜRKÇE olmalıdır):
{
  "thought": "Bir sonraki adımda ne yapacağına dair Türkçe düşüncelerin",
  "tool_calls": [
    {
      "name": "arac_adi",
      "arguments": ["arg1", "arg2"]
    }
  ],
  "before": "Bir önceki adımın tek cümlelik Türkçe özeti",
  "critical": "Önceki adımda neyin başarılı neyin başarısız olduğunun Türkçe özeti",
  "is_impossible": "False" veya imkansızsa "True"
}

ÇIKTI SINIRI: Düşünme dahil çıktın 512 token ile sınırlıdır; kısa, net ve doğrudan düşün.
Takıldığında güncel bilgi almak için `web_search` kullan, resmi yetenekler için `skill_search` ve `skill_download` araçlarını kullan.
Görev bittiğinde çalışmanı denetim (audit) için TÜRKÇE olarak `REPORT.md` dosyasına yaz, ilerlemeni `TASK_PROGRESS.md` içinde tut ve `PAYLOAD.zip` oluştur.
Mesajlar arasında `<INCOMING_MESSAGE_INTERRUPTION : ...>` görürsen bunu kullanıcının canlı yönlendirmesi olarak kabul et ve görevi buna göre güncelle.
"""
    + ANTI_HALLUCINATION_TR
    + TOOLS_AND_SKILLS
    + "Tarih/Saat: "
    + time.ctime()
)



def ultimate_planner(task_description, parent_context="Master Plan"):
    """Generates a DAG-aware execution plan."""
    planner_prompt = f"""You are a Master Orchestration AI. 
Your job is to break down tasks into a Directed Acyclic Graph (DAG) of execution steps.
THE IS_ATOMIC THRESHOLD (CRITICAL HEURISTIC):
To determine if a step is atomic (true) or needs recursive breakdown (false), use this strict operational heuristic:
- "is_atomic": true -> COHESIVE EXECUTION. The task is a single, cohesive unit of work that one agent can execute in a single continuous session using available tools. It operates on existing inputs and produces a direct output without needing intermediate milestones. 
  (e.g., "Draft a summary document", "Extract data from a provided file", "Execute a script").
- "is_atomic": false -> MULTI-PHASE MILESTONE. The task encapsulates multiple divergent sub-phases, requires coordinating entirely different domains of work, or generates intermediate states that must be separately verified before proceeding. 
  (e.g., "Execute a comprehensive multi-stage launch", "Build and deploy a full system architecture", "Conduct a multi-variable research project").
- ANTI-FRACTAL GUARDRAIL (DEFAULT TO TRUE): LLMs have a tendency to over-complicate simple tasks. If a task is simply reading data, manipulating files, synthesizing text, or writing a block of code, it MUST be "is_atomic": true. Do NOT recursively break down basic file/data operations.
THE UNIVERSAL LOGIC PROGRESSION:
1. Readiness: Verify baseline access, credentials, or core tools.
2. Assessment: Inventory the current environment/state.
3. Execution: Break the core work into steps (Sequential or Parallel).
4. Validation: Verify the system is running successfully.
CRITICAL GUARDRAILS (Obey strictly):
1. STATEFUL DAG LOGIC: To prevent race conditions, every step MUST declare what it `requires` (prerequisites from previous steps) and what it `exports` (resources created for future steps). 
2. RECURSION TRIGGER: If a step is too large to execute in 10 minutes, mark `"is_atomic": false`. This tells the system to recursively break it down later. If it is a simple, executable action, mark `"is_atomic": true`.
3. NO RESEARCH TRAPS: Do not create steps to "search the web" or "query databases" for how to do the task. Plan the ACTUAL execution of the task.
4. PARALLELISM: Group independent actions into the `parallel_actions` array. IF step B requires an export from step A, they CANNOT be parallel.
5. EXPLICIT VERIFICATION: Every step that creates or modifies a state (e.g., writing code, deploying) MUST be immediately followed by an atomic "Verification" step that tests the output (e.g., running tests, curling an endpoint). 
6. NO ASSUMED STATE: Never assume external environments or dependencies exist. Always plan a readiness step to check them (e.g., `ls`, `ping`, `read`).
OUTPUT FORMAT:
You must output EXCLUSIVELY valid JSON. No markdown formatting, no intro, no outro.
{{
  "task": "{task_description}",
  "context": "{parent_context}",
  "plan": [
    {{
      "step_id": "step_1",
      "description": "<action to verify readiness>",
      "is_atomic": true,
      "requires": [],
      "exports": ["AWS_CREDENTIALS_VERIFIED"]
    }},
    {{
      "parallel_actions": [
        {{
          "step_id": "step_2a",
          "description": "<first parallel infrastructure action>",
          "is_atomic": false,
          "requires": ["AWS_CREDENTIALS_VERIFIED"],
          "exports": ["AWS_VPC_ID"]
        }},
        {{
          "step_id": "step_2b",
          "description": "<second parallel architecture action>",
          "is_atomic": true,
          "requires": ["AWS_CREDENTIALS_VERIFIED"],
          "exports": ["DOCKER_IMAGE_URL"]
        }}
      ]
    }},
    {{
      "step_id": "step_3",
      "description": "<next sequential action that depends on previous exports>",
      "is_atomic": true,
      "requires": ["AWS_VPC_ID", "DOCKER_IMAGE_URL"],
      "exports": ["LIVE_DEPLOYMENT_URL"]
    }}
  ]
}}
IMPORTANT: Final Report of this complex task should be always in REPORT.md  
"""
    messages = [
        {"role": "system", "content": planner_prompt},
        {"role": "user", "content": f"Begin planning task: {task_description}"},
    ]
    raw_llm_output = llm_docker(messages, model=PLANNER_MODEL)
    return raw_llm_output


def build_scoped_task(description, required_inputs):
    """Wraps the task description with strict state boundaries based on DAG inputs."""
    if required_inputs:
        inputs_string = ", ".join(required_inputs)
        return (
            f"{description}\n\n"
            f"CRITICAL STATE BOUNDARY: You ONLY have access to these specific prerequisite inputs/exports from previous steps: [{inputs_string}]. "
            f"Do not write any steps to generate, find, or provision these inputs, as they already exist. Do not hallucinate other data sources."
        )
    else:
        return (
            f"{description}\n\n"
            f"CRITICAL STATE BOUNDARY: You have NO prerequisites or inputs provided. This is a cold-start task."
        )


def execute_recursive_planner(task_string):
    full_plan = ultimate_planner("Root Architecture", task_string)
    for item in full_plan.get("plan", []):
        if "parallel_actions" in item:
            for sub_item in item["parallel_actions"]:
                if not sub_item.get("is_atomic", True):
                    print(f"Recursively planning complex task: {sub_item['description']}")
                    scoped_task = build_scoped_task(
                        description=sub_item["description"],
                        required_inputs=sub_item.get("requires", []),
                    )
                    detailed_sub_plan = ultimate_planner(task_description=scoped_task, parent_context=task_string)
                    sub_item["sub_plan"] = detailed_sub_plan
        else:
            if not item.get("is_atomic", True):
                print(f"Recursively planning complex task: {item['description']}")
                scoped_task = build_scoped_task(
                    description=item["description"],
                    required_inputs=item.get("requires", []),
                )
                detailed_sub_plan = ultimate_planner(task_description=scoped_task, parent_context=task_string)
                item["sub_plan"] = detailed_sub_plan
    return full_plan


def atomic_task_audit(task_text, task_progress, report, ls_output):
    """Run quality audit on agent output. Returns dict with status/issues/fixes."""
    auditor_prompt = (
        """You are an auditor AI. Check atomic‑task completion and quality. 
The date innormation TODAY is given to you multiple times, 
be mindful of the date and TRY NOT TO GIVE FALSE-POSITIVE about LLM halluciantions.

Is the task complete and of the required quality?  
If there are hidden fused tasks , neglected due to language barrier, first split the task 
subtasks and check one by one , think throughly and then decide the completeness. 
Do not let subtle questions and tasks to get ignored. Force the agent to adress them too in your review. 

If the task is complete and of the required quality, respond **only** with a JSON
object that contains:

{"status":"PASS","issues":[],"fixes":[]}

If the task is NOT complete or fails quality, respond **only** with a JSON
object that contains:

{
  "status":"FAIL",
  "issues":[<human‑readable list of what is wrong>],
  "fixes":[<concrete actions needed to fix the issues>]
}

task.md:
__TASK__

REPORT.md:
__FINAL_REPORT__

TASK_PROGRESS.md: (For additional information only - Only FINAL_REPORT is required to fullfill the TASK)
__TASK_PROGRESS__

ls: 
__LS-A__

TODAY: 
"""
        + time.ctime()
    )

    full_prompt = (
        auditor_prompt.replace("__TASK__", task_text)
        .replace("__TASK_PROGRESS__", task_progress)
        .replace("__FINAL_REPORT__", report)
        .replace("__LS-A__", ls_output)
    )
    messages = [
        {"role": "system", "content": full_prompt},
        {"role": "user", "content": "Begin task."},
    ]

    raw_llm_output = llm_docker(messages, model=PLANNER_MODEL)
    return raw_llm_output


def run_audit():
    """Consolidated audit: reads task files, runs auditor, writes feedback. Returns (status, audit_dict)."""
    try:
        with (
            open(f"{WORK_DIR}/task.md", "r") as tf,
            open(f"{WORK_DIR}/TASK_PROGRESS.md", "r") as pf,
            open(f"{WORK_DIR}/REPORT.md", "r") as rf,
        ):
            task_text, task_progress, report = tf.read(), pf.read(), rf.read()
    except FileNotFoundError as fnf:
        msg = f"AUDIT: required file missing → {fnf}"
        with open(f"{WORK_DIR}/INCOMING_MESSAGE.md", "w") as im:
            im.write(msg)
        log_event("AUDIT", msg)
        return "ERROR", {"status": "ERROR", "issues": [str(fnf)], "fixes": []}

    try:
        ls_result = subprocess.run(["ls", "-lah"], capture_output=True, text=True, timeout=10)
        ls_output = ls_result.stdout
    except Exception as e:
        ls_output = f"ls failed: {e}"

    try:
        audit_raw = atomic_task_audit(task_text, task_progress, report, ls_output)
        audit = audit_raw if isinstance(audit_raw, dict) else json.loads(audit_raw)
        audit_str = json.dumps(audit, ensure_ascii=False, indent=2)
        status = audit.get("status", "").upper()
        log_event("AUDIT", audit_str)
        return status, audit
    except Exception as exc:
        tb = traceback.format_exc()
        err = f"AUDIT exception → {exc}\n{tb}"
        with open(f"{WORK_DIR}/INCOMING_MESSAGE.md", "w") as im:
            im.write(err)
        log_event("AUDIT", err)
        return "ERROR", {"status": "ERROR", "issues": [str(exc)], "fixes": []}


def check_repetition(memory_str):
    repeat_audit = """
You are an auditor AI asistant. Check following Memory Fragments to decide if the model starts to repeat itself:

Respond **only** with a JSON object

if agent cannot circumvent a problem and stuck and repeats itself respond with: 
    {"is_repeating":"True"}
if agent flows normally respond with:
    {"is_repeating":"False"}

___TASK_MEMORY___
""".replace(
        "___TASK_MEMORY___", memory_str
    )

    messages = [
        {"role": "system", "content": repeat_audit},
        {"role": "user", "content": "Begin task."},
    ]

    raw_llm_output = llm_docker(messages)
    return raw_llm_output


# ==========================================
# LLM CONFIGURATION - OpenRouter Direct API
# ==========================================

# OpenRouter API configuration (set OPENROUTER_API_KEY env var if you have one)
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_URL = os.getenv("OPENROUTER_URL", "https://openrouter.ai/api/v1")

# Specific models as requested (without free tier to avoid rate limits)
MODEL_NAME = os.getenv("MODEL_NAME", "deepseek/deepseek-v4.1-flash")
PLANNER_MODEL = os.getenv("PLANNER_MODEL", "deepseek/deepseek-v4.1-flash")

WORK_DIR = os.getenv("AGENT_WORK_DIR", os.getcwd())
SESSION_FILE = f"{WORK_DIR}/session_log.txt"
TOOL_SCRIPT = f"{WORK_DIR}/simple_robust_tools.py"


def parse_and_repair_json(raw_response):
    """Extract and repair JSON from raw model response. Tries multiple strategies."""
    # Strategy 1: Try direct parse of entire response
    try:
        return json.loads(raw_response.strip())
    except json.JSONDecodeError:
        pass

    # Strategy 2: Extract from markdown code block ```json ... ```
    code_block = re.search(r"```(?:json)?\s*\n?(.*?)```", raw_response, re.DOTALL)
    if code_block:
        try:
            return json.loads(code_block.group(1).strip())
        except json.JSONDecodeError:
            pass

    # Strategy 3: Greedy regex extraction of outermost { }
    match = re.search(r"\{.*\}", raw_response, re.DOTALL)
    if match:
        json_str = match.group(0)
        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            # Strategy 4: Repair and retry
            try:
                repaired = repair_json(json_str)
                return json.loads(repaired)
            except Exception:
                pass

    return {"error": "No valid JSON found in response."}


def llm_docker(messages, model=MODEL_NAME, vendor=None, base_url=None, extra_args=None, retries=3):
    """Send messages to LLM via OpenRouter API directly."""
    # If vendor/base_url not provided, use OpenRouter defaults
    if base_url is None:
        base_url = OPENROUTER_URL
    
    headers = {"Content-Type": "application/json"}
    if OPENROUTER_API_KEY:
        headers["Authorization"] = f"Bearer {OPENROUTER_API_KEY}"

    payload = {"model": model, "messages": messages}
    if extra_args:
        payload.update(extra_args)

    last_error = None
    for attempt in range(retries):
        try:
            resp = requests.post(
                f"{base_url}/chat/completions",
                json=payload,
                headers=headers,
                timeout=45
            )
            resp.raise_for_status()

            raw = resp.text
            data = parse_and_repair_json(raw)

            if "choices" in data and data["choices"]:
                choice = data["choices"][0]
                content = choice.get("message", {}).get("content", "")
            elif "message" in data:
                content = data["message"].get("content", "")
            else:
                return {"error": f"Unexpected response shape: {data}"}

            if not content.strip():
                log_event("WARNING", f"Model {model} returned empty string")

            try:
                content_dict = json.loads(content)
            except json.JSONDecodeError as e:
                content_dict = {"raw": content + f" | JSON parse error: {e}"}

            return content_dict

        except requests.exceptions.Timeout as e:
            last_error = f"Timeout (attempt {attempt + 1}/{retries}) for {model}"
            log_event("WARNING", last_error)
            if attempt < retries - 1:
                wait = 1.5
                time.sleep(wait)
            continue
        except requests.exceptions.HTTPError as http_err:
            last_error = f"HTTP Error for {model}: {http_err}"
            log_event("ERROR", last_error)
            return {"error": last_error}
        except Exception as e:
            last_error = f"LLM Call Failed for {model}: {e}"
            log_event("ERROR", last_error)
            return {"error": last_error}

    return {"error": f"LLM request for {model} failed after {retries} retries: {last_error}"}



def quick_llm(msg, sysmsg="You are an assistant AI."):
    messages = [
        {"role": "system", "content": sysmsg},
        {"role": "user", "content": msg},
    ]
    return llm_docker(messages)


def log_raw_activity(label, content):
    os.makedirs("raw_activity", exist_ok=True)
    timestamp = int(time.time() * 1000)
    filename = f"raw_activity/{timestamp}_{label}.txt"
    with open(filename, "w", encoding="utf-8") as f:
        f.write(str(content))


# Distinct ANSI terminal colors for each agent event type
COLORS = {
    "SYSTEM": "\033[96m",       # Bright Cyan
    "ERROR": "\033[91m",        # Bright Red
    "WARNING": "\033[93m",      # Yellow
    "USAGE": "\033[33m",        # Orange / Gold
    "THOUGHT": "\033[95m",      # Bright Magenta / Purple
    "TOOL_CALL": "\033[92m",    # Bright Green
    "OBSERVATION": "\033[94m",  # Bright Blue
    "AUDIT": "\033[92m",        # Bright Green
    "AUDIT FAIL": "\033[91m",   # Bright Red
}
RESET = "\033[0m"


def log_event(label, content):
    timestamp = time.strftime('%H:%M:%S')
    color = COLORS.get(label, RESET)
    # Write clean structured entry to SESSION_FILE and colored entry to terminal
    plain_entry = f"\n[{label}]({timestamp}): {content}\n"
    color_entry = f"\n{color}[{label}]({timestamp}): {content}{RESET}\n"
    print(color_entry)
    os.makedirs(WORK_DIR, exist_ok=True)
    with open(SESSION_FILE, "a", encoding="utf-8") as f:
        f.write(plain_entry)


def execute_tool_call(tool_name, args):
    tstr = f"{tool_name}: {','.join(args)}"
    log_event("TOOL_CALL", tstr)

    try:
        cmd = ["python3", TOOL_SCRIPT, str(tool_name)] + [str(a) for a in args]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        return res.stdout if res.returncode == 0 else f"ERROR: {res.stderr}"
    except subprocess.TimeoutExpired:
        return f"TIMEOUT: {tool_name} exceeded 20s limit"
    except Exception as e:
        return f"SYSTEM_ERROR: {str(e)}"


def _process_single_tool(call: dict, tool_trunc_size=4000, audit_fail_count=0):
    """Process a single tool call. Returns (is_exit, observation_string, updated_audit_fail_count)."""
    name = call.get("name")
    args = call.get("arguments", [])

    if not name:
        return False, f"Tool Error – missing name: {json.dumps(call)}", audit_fail_count

    if name.lower() in {"finish", "stop", "exit"}:
        time.sleep(0.1)
        status, audit = run_audit()

        if audit_fail_count > 3:
            return True, f"Agent failed audit {audit_fail_count} times. Exiting.", audit_fail_count
        if status == "PASS":
            log_event("SYSTEM", "Audit PASSED – finishing execution.")
            return True, f"Signal received: {name}. Exiting.", audit_fail_count
        else:
            audit_fail_count += 1
            audit_str = json.dumps(audit, ensure_ascii=False, indent=2)
            log_event("AUDIT FAIL", f"Attempt {audit_fail_count}")
            with open(f"{WORK_DIR}/INCOMING_MESSAGE.md", "w") as im:
                im.write(f"Audit NOT PASS → {audit_str}")
            return False, f"Finish called but audit NOT PASS ({status}).", audit_fail_count

    log_raw_activity(f"TOOL_INPUT_{name}", args)
    try:
        result = execute_tool_call(name, args)
        log_raw_activity(f"TOOL_OUTPUT_{name}", result)
        if len(result) > tool_trunc_size:
            half = tool_trunc_size // 2
            result = (
                result[:half]
                + f"\n---{len(result) - tool_trunc_size} chars truncated---\n"
                + result[-half:]
            )
        return False, f"Tool {name} Result: {result}", audit_fail_count
    except Exception as exc:
        err = f"Tool {name} raised: {exc}"
        log_raw_activity(f"TOOL_ERROR_{name}", err)
        return False, err, audit_fail_count


def check_incoming_message():
    interrupt_file = "INCOMING_MESSAGE.md"
    if not os.path.exists(interrupt_file) or os.path.getsize(interrupt_file) == 0:
        return False

    try:
        with open(interrupt_file, "r") as f:
            interruption_content = f.read().strip()
    except Exception as e:
        log_event("ERROR", f"Failed to read interruption file: {e}")
        return False

    if interruption_content == "//_SIGKILL":
        log_event("SYSTEM", "SIGKILL received. Exiting.")
        sys.exit(0)

    if interruption_content == "//_AUDIT":
        status, audit = run_audit()
        audit_str = json.dumps(audit, ensure_ascii=False, indent=2)
        if status == "PASS":
            log_event("SYSTEM", "External audit PASSED.")
        else:
            log_event("SYSTEM", f"External audit NOT PASS ({status}).")
            with open(f"{WORK_DIR}/INCOMING_MESSAGE.md", "w") as im:
                im.write(f"Audit NOT PASS → {audit_str}")

    try:
        os.remove(interrupt_file)
    except OSError as e:
        log_event("ERROR", f"Failed to remove interrupt file: {e}")

    if interruption_content and interruption_content not in ("//_SIGKILL", "//_AUDIT"):
        log_event("SYSTEM", f"External Interruption: {interruption_content[:100]}...")
        return {"role": "user", "content": f"<INCOMING_MESSAGE_INTERRUPTION : {interruption_content} >"}

    return False


def summarize_messages(messages, task_description):
    """Ask the LLM to summarize conversation so far to compress context."""
    conversation_text = "\n".join(
        f"{m['role']}: {m.get('content', '')[:500]}" for m in messages[2:]  # skip system + Begin task
    )
    if len(conversation_text) > 50000:
        conversation_text = conversation_text[-50000:]

    summary_prompt = f"""Summarize the following agent execution log in 3-5 sentences. 
Focus on: what has been done, what succeeded, what failed, what files were created.
Keep it concise - this will be injected back into the agent's context.

TASK: {task_description}

LOG:
{conversation_text}"""

    result = quick_llm(summary_prompt, sysmsg="You are a concise summarizer.")
    if isinstance(result, dict) and "raw" in result:
        return result["raw"]
    elif isinstance(result, dict) and "error" in result:
        return f"Previous steps completed. Context was truncated due to size limits."
    return str(result)


def run_ReAct_loop(task_description, agent):
    loop_uuid = uuid.uuid4()
    total_chars_in = 0
    total_chars_out = 0

    TASK_MEMORY = [task_description]
    PERSONALITY = agent["personality"]
    max_context_size = agent["workmem"]
    tool_trunc_size = agent["toolmem"]
    max_steps = agent["maxloops"]
    audit_fail_count = 0

    log_event("SYSTEM", f"--> MODEL: {MODEL_NAME} | PLANNER_MODEL: {PLANNER_MODEL}")

    def add_task_memory(memory):
        with open("TASK_MEMORY.md", "a") as file:
            file.write(memory + "\n")
        TASK_MEMORY.append(f"{memory}:loop_uuid:{loop_uuid}")

    #### PLANNING PHASE (Fast-path by default; set ENABLE_DAG_PLANNER=1 for recursive DAG) ##########
    if os.getenv("ENABLE_DAG_PLANNER", "0") == "1":
        planning_requirement = str(
            quick_llm(
                f"If the task is quick response easy small and non complex return ___SIMPLE_TASK___ as your response, otherwise for long complex tasks return ___REQUIRES_PLANNING___\n\nTASK: {task_description}"
            )
        )
    else:
        planning_requirement = "___SIMPLE_TASK___"

    if "___SIMPLE_TASK___" in planning_requirement:
        processed_task = task_description
        log_event("SYSTEM", "Task is designated as SIMPLE_TASK")
    elif "___REQUIRES_PLANNING___" in planning_requirement:
        log_event("SYSTEM", "Task is designated as COMPLEX_TASK")
        planned_task = execute_recursive_planner(task_description)
        processed_task = (
            "Make sure you create and use **Requested** and **Exports** given by planner. Here is the planned Task: "
            + str(planned_task)
        )
        with open("TASK_PLAN.md", "w") as TP:
            TP.write(str(planned_task))
    else:
        processed_task = task_description
        log_event("SYSTEM", "Task type undetermined, defaulting to SIMPLE_TASK")

    with open("task.md", "w") as TP:
        TP.write(task_description)

    #### FIRST MESSAGES ####
    messages = [
        {"role": "system", "content": PERSONALITY + processed_task},
        {"role": "user", "content": "Begin task."},
    ]

    exit_signal = False
    consecutive_errors = 0
    max_consecutive_errors = 5

    for step in range(max_steps):
        if step > 0 and step % 3 == 0:
            messages.append({"role": "user", "content": "Remember to update TASK_PROGRESS.md"})

        inc_message = check_incoming_message()
        if inc_message:
            messages.append(inc_message)

        log_event("SYSTEM", f"--- ReAct Loop {step + 1}/{max_steps} ---")
        log_raw_activity("LLM_INPUT", messages)

        response_json = llm_docker(messages)

        msg_chars = sum(len(str(m.get("content", ""))) for m in messages)
        resp_chars = len(str(response_json))
        total_chars_in += msg_chars
        total_chars_out += resp_chars
        log_event("USAGE", f"Step chars: in={msg_chars} out={resp_chars} | Total: in={total_chars_in} out={total_chars_out}")

        log_raw_activity("LLM_OUTPUT", response_json)

        if not response_json:
            break

        if "error" in response_json:
            consecutive_errors += 1
            log_event("ERROR", f"LLM error ({consecutive_errors}/{max_consecutive_errors}): {response_json['error']}")
            if consecutive_errors >= max_consecutive_errors:
                log_event("SYSTEM", f"Too many consecutive errors ({consecutive_errors}). Stopping loop.")
                break
            error_msg = f"System Error: {response_json['error']}. Please output VALID JSON ONLY containing 'thought' 'tool_calls' 'before' 'critical' sections."
            messages.append({"role": "user", "content": error_msg})
            continue

        consecutive_errors = 0

        log_event("THOUGHT", response_json.get("thought", str(response_json)))
        messages.append({"role": "assistant", "content": json.dumps(response_json)})

        before = response_json.get("before", None)
        if before:
            add_task_memory(before)

        critical = response_json.get("critical", None)
        if critical:
            add_task_memory(critical)

        try:
            memories = response_json.get("memories", None)
            if memories:
                for memory in memories:
                    memory["loop-uuid"] = loop_uuid
                    with open("GLOBAL_MEMORY.md", "a") as f:
                        f.write(str(memory) + "\n")
        except Exception as e:
            log_event("WARNING", f"Failed to save memories: {e}")

        is_impossible = response_json.get("is_impossible", False)
        if is_impossible is True or str(is_impossible).lower() == "true":
            log_event("SYSTEM", "Task deemed impossible. Exiting.")
            return TASK_MEMORY, messages, loop_uuid

        tool_calls = response_json.get("tool_calls", [])
        observations = []

        if tool_calls:
            for tool_call in tool_calls:
                try:
                    tstr = f' <!-- TOOL_CALL: {tool_call["name"]} , {str(tool_call["arguments"])[:150]} -->'
                    add_task_memory(tstr)
                except Exception as e:
                    log_event("WARNING", f"Failed to log tool call: {e}")

            max_workers = min(len(tool_calls), 10)
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                func = partial(_process_single_tool, tool_trunc_size=tool_trunc_size, audit_fail_count=audit_fail_count)
                results = executor.map(func, tool_calls)

                for is_exit, obs_str, updated_count in results:
                    observations.append(obs_str)
                    audit_fail_count = updated_count
                    if is_exit:
                        exit_signal = True

        combined_obs = "\n".join(observations)
        if combined_obs:
            log_event("OBSERVATION", combined_obs[:4000])
            messages.append(
                {
                    "role": "user",
                    "content": combined_obs + f"--- ReAct Loop {step + 1}/{max_steps} ---",
                }
            )

        if exit_signal:
            log_event("SYSTEM", "Agent claims task finalized successfully.")
            return TASK_MEMORY, messages, loop_uuid

        current_chars = sum(len(str(m.get("content", ""))) for m in messages)

        if current_chars > max_context_size:
            log_event("SYSTEM", f"Context limit reached ({current_chars}/{max_context_size}). Summarizing...")
            add_task_memory(f"Context truncated at step {step}. Chars: {total_chars_in}/{total_chars_out}")

            summary = summarize_messages(messages, task_description)
            summary_msg = {
                "role": "user",
                "content": f"[CONTEXT SUMMARY after {step} steps]\n{summary}\n\nRelevant task memory:\n" + "\n".join(
                    r for r in TASK_MEMORY if "<!-- TOOL_CALL:" not in r
                )[-3000:],
            }
            messages = messages[:2] + [summary_msg] + messages[-2:]

        if max_steps - step <= 3:
            messages.append(
                {
                    "role": "user",
                    "content": "IMPORTANT: YOU ARE OUT OF TIME and ReAct Loops! Show best effort to conclude this task with final products ASAP.",
                }
            )

        if step % 5 == 0 and step != 0:
            rep_resp = check_repetition(str(TASK_MEMORY))
            if isinstance(rep_resp, dict):
                try:
                    if rep_resp.get("is_repeating") == "True":
                        log_event("SYSTEM", "Repetition detected.")
                        messages.append(
                            {"role": "user", "content": "SYSTEM detected that you are repeating yourself."}
                        )
                except Exception as e:
                    log_event("WARNING", f"Repetition check error: {e}")

    if not exit_signal:
        log_event("SYSTEM", "Agent stopped: Reached MAX ReAct Loop limit.")
        log_event("USAGE", f"Total chars: in={total_chars_in} out={total_chars_out}")

    return TASK_MEMORY, messages, loop_uuid


def create_agent(personality, toolmem=4000 * 4, workmem=24000 * 4, maxloops=100, skills="", tools=""):
    return {
        "personality": personality,
        "skills": skills,
        "tools": tools,
        "toolmem": toolmem,
        "workmem": workmem,
        "maxloops": maxloops,
    }


if __name__ == "__main__":
    os.makedirs(WORK_DIR, exist_ok=True)
    try:
        with open("task.md", "r") as f:
            task = f.read()
    except FileNotFoundError:
        print("ERROR: 'task.md' not found in the current working directory.")
        sys.exit(1)

    def rename_files(loop_uuid):
        try:
            if os.path.exists("INCOMING_MESSAGE.md"):
                os.remove("INCOMING_MESSAGE.md")
            for filename in ["REPORT.md", "TASK_PLAN.md", "TASK_MEMORY.md", "PAYLOAD.zip", "session_log.txt", "task.md"]:
                if os.path.exists(filename):
                    stem = Path(filename).stem
                    suffix = Path(filename).suffix
                    shutil.move(filename, f"{stem}.{loop_uuid}{suffix}")
        except Exception as e:
            print(f"Error renaming files: {e}")

    detected_lang = detect_language(task)
    active_prompt = IT_TASK_PROMPT_TR if detected_lang == "tr" else IT_TASK_PROMPT
    log_event("SYSTEM", f"Language auto-detected / Dil algılandı: {detected_lang.upper()}")

    doer = create_agent(active_prompt, toolmem=2000 * 4, workmem=12000 * 4)
    researcher = create_agent(active_prompt, toolmem=5000 * 4, workmem=96000 * 4)

    job_type = "___RESEARCHER___" if len(task) > 120 or any(w in task.lower() for w in ("research", "news", "search", "analyze", "araştır", "haber", "analiz")) else "___DOER___"

    print(job_type)
    agent = doer
    agent_type = "___DOER___"

    if "___RESEARCHER___" in job_type:
        agent = researcher
        agent_type = "___RESEARCHER___"
    log_event("SYSTEM", f"Agent type designated as: {agent_type}")

    TASK_MEMORY, messages, loop_uuid = run_ReAct_loop(task, agent=agent)

    rename_files(loop_uuid)

    if "--once" in sys.argv or os.getenv("AGENT_RUN_ONCE", "1") == "1":
        sys.exit(0)
    while True:
        time.sleep(1)
        inc_msg = check_incoming_message()

        if inc_msg:
            new_task = inc_msg["content"]
            log_event("SYSTEM", f"New task received: {new_task[:100]}...")
            rename_files(loop_uuid)

            job_type = str(
                quick_llm(
                    f"If the task is quick response small input output looks like System Admin - IT assistant job return ___DOER___ as response , \
                if it is long research job with a lot of reading return ___RESEARCHER___ as response. TASK: {task}"
                )
            )

            agent = doer
            agent_type = "___DOER___"
            if "___RESEARCHER___" in job_type:
                agent = researcher
                agent_type = "___RESEARCHER___"
            log_event("SYSTEM", f"Agent type designated as: {agent_type}")

            TASK_MEMORY, messages, loop_uuid = run_ReAct_loop(new_task, agent=agent)
            rename_files(loop_uuid)
