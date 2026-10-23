import os
import re
import json
import subprocess
import sys
import concurrent.futures
import requests
import time
from pathlib import Path
try:
    from json_repair import repair_json
except ImportError:
    repair_json = lambda s: s

def load_dotenv_simple():
    """Lightweight .env loader so python-dotenv is not required."""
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
import json
import uuid
from functools import partial


DEBUG = True
TIMEOUT = 60

HARD_LLM_CALL_LIMIT = 100
HARD_TOOL_CALL_LIMIT = 300
CONSECUTIVE_CALL_FAIL = 0


def dlog(x):
    if DEBUG:
        print(f"<Dlog>:{x}")
    else:
        return x


ANTI_HALLUCINATION = """

🛑 ANTI-HALLUCINATION & VERIFICATION GUARDRAILS:
1. NEVER ASSUME SUCCESS: Just because you executed a tool does not mean it worked. You MUST observe the tool's output to confirm success before proceeding.
2. GROUNDED TRUTH: Do not make up file paths, code blocks, or data. Rely EXCLUSIVELY on the exact outputs provided by `read`, `list`, `web_search`, or `run_shell`. 
3. VERIFY AFTER WRITE: If you use `write`, `append`, or `edit`, you MUST use `read` or `run_shell` (e.g., `cat`, `ls -la`, or running the script) in the NEXT turn to verify the file was created and is correct.
4. STOP ON FAILURE: If a required tool step fails, DO NOT pretend it succeeded. Analyze the error output and correct your approach.
"""

MICRO_TOOLS = """
Tool calls are concurrent, do not call dependent ones at once.
Available Tools <args:str>:
    list <path>
    mkdir <path>
    read <path>
    write <path> <content>
    append <path> <content>
    edit(path, old, new, occurrence)  # all args str
    web_search(query, num_results)  # all args str
    web_fetch <url> <max_chars>
    web_fetch2file <url> <file_path> <raw> gets the complete page to a file , send "1" for raw to get raw html
    http <method> <url> <data> <headers>: runs http requests directly
    run_shell_command <command>
    run_shell_script <file_path>
    run_python_script <file_path>
    pip_install <packages>  # do not use concurrent to itself
    apt_install <packages> # do not use concurrent to itself
    skill_search <query>: search verified official skills (Claude/Anthropic, Google, OpenAI)
    skill_download <url_or_skill_name>: download & use a verified SKILL.md (asks user permission first)
    timestamp: gets current timestamp
    finish: CALL THIS WHEN YOU ARE DONE

    All tool call arguments must be str
    If you need wget curl etc tools , you can install them via apt_install and then use them 
"""

SUB_AGENT_PROMPT = (
    """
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
  "is_impossible": "False" or "Why it is impossible - if task proven to be impossible or needs user inervention like missing passwords etc"
}

Final output is on agent_payload.zip
"""
    + ANTI_HALLUCINATION
    + MICRO_TOOLS
    + "Time: "
    + time.ctime()
)

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_URL = os.getenv("OPENROUTER_URL", "https://openrouter.ai/api/v1")
VENDOR = "openrouter"
MODEL_NAME = os.getenv("MODEL_NAME", "deepseek/deepseek-v4.1-flash")
DOCKER_URL = OPENROUTER_URL

# Constants from context [2]
TTINP = 0
TTOUT = 0  # Total Token Counts

sub_agent_id = uuid.uuid4()

WORK_DIR = os.getenv("AGENT_WORK_DIR", os.getcwd())
SESSION_FILE = f"{WORK_DIR}/session_log_sub_agent.{sub_agent_id}.txt"
TOOL_SCRIPT = f"{WORK_DIR}/simple_robust_tools.py"
GLOBAL_MEMORIES = []
num_AGENT_FAILS = 0


def parse_and_repair_json(raw_response):
    """Extract and repair JSON from raw model response."""
    try:
        # Regex to isolate JSON block
        match = re.search(r"\{.*\}", raw_response, re.DOTALL)
        if not match:
            return {"error": "No JSON object found in response."}

        json_str = match.group(0)

        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            # fallback to repair_json if available
            repaired_json = repair_json(json_str)
            return json.loads(repaired_json)

    except json.JSONDecodeError as e:
        return {"error": f"Invalid JSON format: {str(e)}"}
    except Exception as e:
        return {"error": f"Unexpected error: {str(e)}"}


def llm_docker(messages, model=MODEL_NAME, vendor=VENDOR, base_url=DOCKER_URL, extra_args=None):
    global HARD_LLM_CALL_LIMIT
    global CONSECUTIVE_CALL_FAIL

    if HARD_LLM_CALL_LIMIT <= 0:
        log_event("SYSTEM", "HARD_LLM_CALL_LIMIT is Reached. Exiting... ")
        exit()
    else:
        HARD_LLM_CALL_LIMIT -= 1

    if CONSECUTIVE_CALL_FAIL > 3:
        log_event("SYSTEM", "CONSECUTIVE_CALL_LIMIT is Reached. Exiting... ")
        exit()

    if "NVIDIA-Nemotron-3-Super-120B-A12B" in MODEL_NAME:
        print("NVIDIA-Nemotron-3-Super-120B-A12B detected , thinking is disabled by extra_args")
        extra_args = {"extra_body": {"enable_thinking": False}}

    """Send messages to LLM via Docker gateway and return a dict response."""
    payload = {"model": model, "messages": messages}
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {OPENROUTER_API_KEY}"}
    if extra_args:
        payload.update(extra_args)

    try:
        dlog("Calling dokcer LLM")
        resp = requests.post(f"{OPENROUTER_URL}/chat/completions", json=payload, headers=headers, timeout=TIMEOUT)
        resp.raise_for_status()  # 500/404 etc.

        raw = resp.text
        data = parse_and_repair_json(raw)

        # Validate structure
        if "choices" in data and data["choices"]:
            # Open‑AI‑style response
            choice = data["choices"][0]
            content = choice.get("message", {}).get("content", "")
        elif "message" in data:
            # Direct Ollama response
            content = data["message"].get("content", "")
        else:
            # Unexpected shape – treat the whole payload as raw text
            return {"error": f"Unexpected response shape: {data}"}

        if not content.strip():
            print("\n[!] Warning: Model returned an empty string!")
            print(f"    --> Finish Reason: {choice.get('finish_reason', 'UNKNOWN')}")
            print(f"    --> Usage Stats: {data.get('usage', 'UNKNOWN')}")
            print(f"    --> Raw Output: {data}")

        # Attempt to parse inner JSON in message content
        try:
            content_dict = json.loads(content)
        except json.JSONDecodeError as e:
            content_dict = {"raw": content + f"Try to return correct json error {e}"}

        CONSECUTIVE_CALL_FAIL = 0
        return content_dict

    except requests.exceptions.HTTPError as http_err:
        CONSECUTIVE_CALL_FAIL += 1
        print(f"\n[!] HTTP Error: {http_err}")
        print(f"    Raw Response Details: {resp.text}")
        return {"error": f"HTTP Error: {str(http_err)}"}

    except Exception as e:
        CONSECUTIVE_CALL_FAIL += 1
        log_event("ERROR", f"LLM Call Failed: {e}")
        return {"error": f"LLM Call Failed: {str(e)}"}


def quick_llm(
    msg, sysmsg="You are an assistant AI.", model=MODEL_NAME, vendor=VENDOR, base_url=DOCKER_URL, extra_args=None
):
    messages = [
        {"role": "system", "content": sysmsg},
        {"role": "user", "content": msg},
    ]

    return llm_docker(messages)


# Define ANSI color codes
COLORS = {
    "SYSTEM": "\033[91m",  # Red
    "ERROR": "\033[91m",  # Red
    "TOOL_CALL": "\033[92m",  # Green
    "TOTAL TOKEN USAGE": "\033[33m",  # Orange/Yellow
    "OBSERVATION": "\033[0m",  # Natural/Reset
}
RESET = "\033[0m"


def log_event(label, content):
    timestamp = time.ctime().split()[3:-1]

    # Raw string for the log file (no messy color codes)
    entry = f"\n[{label}]({timestamp}): {content}\n"
    color = COLORS.get(label, RESET)
    color_entry = f"{color}[{label}]({timestamp}): {content}{RESET}\n"
    print(color_entry)

    # Ensure directory exists before writing logs
    os.makedirs(WORK_DIR, exist_ok=True)
    with open(SESSION_FILE, "a") as f:
        f.write(color_entry)


def execute_tool_call(tool_name, args):
    global HARD_TOOL_CALL_LIMIT
    if HARD_TOOL_CALL_LIMIT <= 0:
        log_event("SYSTEM", "HARD_TOOL_CALL_LIMIT is Reached. Exiting... ")
        exit()
    HARD_TOOL_CALL_LIMIT -= 1

    tstr = f"{tool_name}: {','.join(args)}"
    log_event("TOOL_CALL", tstr)

    try:
        # Cast tool_name into string safely
        cmd = ["python3", TOOL_SCRIPT, str(tool_name)] + [str(a) for a in args]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
        return res.stdout if res.returncode == 0 else f"ERROR: {res.stderr}"

    except Exception as e:
        return f"SYSTEM_ERROR: {str(e)}"


# [MODIFIED] Helper function strictly for processing items in the thread pool


def atomic_task_audit(audit_material):
    auditor_prompt = (
        (
            """

You are an auditor AI. Check atomic‑task completion and quality. 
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
TODAY """
            + time.ctime()
            + "Status:\n"
        )
        + audit_material
    )

    # print(full_prompt)
    messages = [
        {"role": "system", "content": auditor_prompt},
        {"role": "user", "content": "Begin task."},
    ]

    raw_llm_output = llm_docker(messages, model=MODEL_NAME, vendor=VENDOR)
    return raw_llm_output


def _process_single_tool(call: dict, TOOL_TRUNC_CHAR_SIZE=1000):
    TOOL_TRUNC_CHAR_SIZE = int(TOOL_TRUNC_CHAR_SIZE)
    global num_AGENT_FAILS
    global GLOBAL_MEMORIES

    name = call.get("name")
    args = call.get("arguments", [])

    if not name:
        return False, f"Tool Error – missing name: {json.dumps(call)}"

    # ----------  FINISH / STOP / EXIT ----------
    if name.lower() in {"finish", "stop", "exit"}:
        time.sleep(0.1)
        try:
            audit_raw = atomic_task_audit('\n'.join(GLOBAL_MEMORIES))
            audit = audit_raw if isinstance(audit_raw, dict) else json.loads(audit_raw)
            audit_str = json.dumps(audit, ensure_ascii=False, indent=2)
            status = audit.get("status", "").upper()
            # log_event("ATOMIC‑TASK‑AUDIT", audit_str)

        except Exception as exc:  # any parsing / LLM error
            tb = traceback.format_exc()
            err = f"ATOMIC‑TASK‑AUDIT exception → {exc}\n{tb}"
            with open(f"{WORK_DIR}/INCOMING_MESSAGE.md", "w+") as im:
                im.write(err)
            # log_event("ATOMIC‑TASK‑AUDIT", err)
            return False, f"Audit failed: {exc}"

        if num_AGENT_FAILS > 2:
            return True, f"AGENT has failed to PASS the AUDIT more than 3 times: {name}. Exiting."

        if status == "PASS":
            log_event("SYSTEM", "Audit PASSED – finishing execution.")
            return True, f"Signal received: {name}. Exiting."

        else:
            num_AGENT_FAILS += 1
            with open(f"{WORK_DIR}/INCOMING_MESSAGE.md", "w+") as im:
                im.write(f"Audit NOT PASS → {audit_str}")
            return False, f"Signal received: finish but audit NOT PASS ({status})."

    # ----------  ANY OTHER TOOL ----------
    try:
        dlog(f"Calling TOOL ...{name} {args}")
        result = execute_tool_call(name, args)
        if len(result) > TOOL_TRUNC_CHAR_SIZE:
            half_size = TOOL_TRUNC_CHAR_SIZE // 2
            result = (
                result[:half_size]
                + f"\n---{len(result)-TOOL_TRUNC_CHAR_SIZE} characters truncated in the midde----\n"
                + result[-half_size:]
            )  # LETS TRUNCATE SUPER LONG RESULTS (like find /)
        return False, f"Tool {name} Result: {result}"
    except Exception as exc:
        err = f"Tool {name} raised: {exc}"
        return False, err


def run_sub_agent(task, agent):
    loop_uuid = uuid.uuid4()
    global TTINP
    global TTOUT
    global GLOBAL_MEMORIES
    TASK_MEMORY = []
    PERSONALITY = agent["personality"]  # THIS TIME IT INCLUDE SKILLS
    MAX_CONTEXT_CHAR_SIZE = agent["workmem"]
    TOOL_TRUNC_CHAR_SIZE = agent["toolmem"]
    MAX_STEPS = agent["maxloops"]

    log_event("SYSTEM", f"--> MODEL: {MODEL_NAME}")

    def add_TASK_MEMORY(memory):
        memory = str(memory) + ":loop_uuid:" + str(loop_uuid)
        with open(f"TASK_MEMORY_sub_agent_{sub_agent_id}.md", "+a") as file:
            file.writelines(memory + "\n")
        TASK_MEMORY.append(memory)
        GLOBAL_MEMORIES.append(memory)

    add_TASK_MEMORY(task)
    #### PLANNING PHASE ##########

    lang_hint = "\nNOT: Görev Türkçe olduğu için tüm düşüncelerini (thought) ve raporlarını TÜRKÇE yaz.\n" if any(c in set("çğıöşüÇĞİÖŞÜ") for c in task) else ""
    messages = [
        {"role": "system", "content": PERSONALITY + SUB_AGENT_PROMPT + lang_hint},
        {"role": "user", "content": "Begin task:\n" + task},
    ]

    dlog("ReAct loop entry ...")
    for step in range(MAX_STEPS):
        log_event("SYSTEM", f"--- ReAct Loops is at {step + 1} out of {MAX_STEPS} ---")
        dlog("Reactloop main LLM call")
        response_json = llm_docker(messages)

        msg_size = int(len(str(messages)) / 3.5)
        TTINP += msg_size
        TTOUT += int(len(str(response_json)) / 3.5)
        log_event("TOTAL TOKEN USAGE", f"Input estimate: {TTINP} Output estimate:{TTOUT} , Current: {msg_size}")

        if not response_json:
            break

        # SLICK UPGRADE: If the LLM messed up the JSON, tell it to fix it!
        if "error" in response_json:
            error_msg = f"System Error: {response_json['error']}. Please output VALID JSON ONLY containing 'thought' 'tool_calls' 'before' 'critical' sections ."
            log_event("OBSERVATION", error_msg)
            messages.append({"role": "user", "content": error_msg})
            continue  # Try again

        dlog("Processing Thought")
        thought = response_json.get("thought", str(response_json))
        log_event("THOUGHT", thought)
        messages.append({"role": "assistant", "content": json.dumps(response_json)})
        if not isinstance(response_json, dict):
            messages.append({"role": "user", "content": "Please send a valid json output"})

        dlog("Adding TASK memories")
        before = response_json.get("before", None)
        if before:
            add_TASK_MEMORY(before)

        critical = response_json.get("critical", None)
        if critical:
            add_TASK_MEMORY(critical)

        dlog("Checking is_impossible status.")
        try:
            is_impossible = response_json.get("is_impossible", False)
            print(str(is_impossible))
            if not ("False" in is_impossible or is_impossible == False):
                log_event("SYSTEM", f"Task seems to be impossible, Exiting : {str(is_impossible)}")
                return TASK_MEMORY, messages, loop_uuid
        except Exception as e:
            print(f"err:{e}")

        dlog("Collecting tool_calls from json")
        tool_calls = response_json.get("tool_calls", [])
        observations = []
        exit_signal = False
        # for tc in tool_calls:
        #    log_event('TOOL_CALL',tc["name"],tc["arguments"])

        dlog("Calling tools...")
        if tool_calls:
            # SLICK UPGRADE: Cap concurrent workers to prevent OS crashes on massive tool call arrays
            max_workers = min(len(tool_calls), 10)
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                func = partial(_process_single_tool, TOOL_TRUNC_CHAR_SIZE=TOOL_TRUNC_CHAR_SIZE)
                results = executor.map(func, tool_calls)
                # results = executor.map(_process_single_tool, tool_calls)

                for is_exit, obs_str in results:
                    if "Audit failed:" in obs_str:
                        add_TASK_MEMORY(obs_str)
                    observations.append(obs_str)
                    if is_exit:
                        exit_signal = True

        dlog("Appending calls to messages as observations")
        combined_obs = "\n".join(observations)

        if combined_obs:
            log_event("OBSERVATION", combined_obs)
            messages.append(
                {
                    "role": "user",
                    "content": combined_obs + f"--- ReAct Loops is at {step + 1} out of {MAX_STEPS} ---",
                }
            )

        if exit_signal:
            log_event("SYSTEM", "Agent claims that Task finalized successfully.")
            return TASK_MEMORY, messages, loop_uuid

        # add_TASK_MEMORY(thought[:100] + "<trunced>" + thought[-100:])
        # for obs in observations:
        #    add_TASK_MEMORY(obs[:100] + "<trunced>" + obs[-100:])

        ######### TRIM MEMORY AND MESSAGES ############
        cleaned_mem = []
        for mem in TASK_MEMORY:
            cleaned_mem.append(mem.split(":loop_uuid")[0])

        cleaned_mem_txt = "\n".join(cleaned_mem)
        # log_event("MEMORY", cleaned_mem_txt)

        task_memory_message = [
            {
                "role": "user",
                "content": f"Your Memory (context-window) is truncated. \nTASK_MEMORY:\n {cleaned_mem_txt}",
            }
        ]

        messages = messages[:2] + task_memory_message + messages[-5:]

        if step % 10 == 0 and step > 0:
            mem_summary = quick_llm(
                msg="Synthasize these facts:\n" + "\n".join(cleaned_mem[:-5]),
                sysmsg="""
                You are a fact synthasizing AI. You only output JSON objects.
                YOUR OUTPUT FORMAT:
                {syn_facts:[syn_fact1,syn_fact2,syn_fact3...]} 
                Please deduplicate and synthasize these memory fragments:\n
            """,
            )

            if mem_summary:
                try:
                    syn_facts = mem_summary["syn_facts"]
                    TASK_MEMORY = syn_facts + cleaned_mem[-5:]
                except Exception as e:
                    print(e)
                    try:
                        syn_facts = mem_summary["raw"]
                        TASK_MEMORY = [syn_facts] + cleaned_mem[-5:]
                    except Exception as e2:
                        print(e2)

        if step % 5 == 0 and step > 0:
            remember = [
                {
                    "role": "user",
                    "content": """REMEMBER: Remember to call finish tool when your job is done and remember to create a final 
                    report and include your output on it if external binary files inlcude their locations or links in it""",
                }
            ]
            messages += remember

        if MAX_STEPS - step <= 3:
            best_effort = [
                {
                    "role": "user",
                    "content": "IMPORTANT: YOU ARE OUT OF TIME and ReAct Loops! You should show best effort to conclude this task with final products ASAP.",
                }
            ]
            messages += best_effort

    if not exit_signal:
        log_event("SYSTEM", "Agent stopped: Reached MAX ReAct Loop limit.")
        log_event("TOTAL TOKEN USAGE", f"Input estimate: {TTINP} Output estimate:{TTOUT}")

    return TASK_MEMORY, messages, loop_uuid


def create_agent(personality, toolmem=2000 * 4, workmem=48000 * 4, maxloops=50, skills="", tools=""):
    return {
        "personality": personality,
        "skills": skills,
        "tools": tools,
        "toolmem": toolmem,
        "workmem": workmem,
        "maxloops": maxloops,
    }


if __name__ == "__main__":
    task, spec = sys.argv[1:3]
    os.makedirs(WORK_DIR, exist_ok=True)
    my_agent = create_agent(spec, toolmem=1000 * 4, workmem=40000 * 4, maxloops=25)
    log_event("SYSTEM", f"Agent type designated as: str{my_agent}")

    TASK_MEMORY, messages, loop_uuid = run_sub_agent(task, agent=my_agent)  # Research adjustment
