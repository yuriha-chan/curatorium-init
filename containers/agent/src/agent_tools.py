from sdk import rpc, service

def tool(name, description, properties, required=()):
    return {"name":name, "description":description, "parameters":{"type":"object","properties":properties,"required":list(required),"additionalProperties":False}}

STRING = {"type":"string"}
ID = {"type":"integer"}
IDS = {"type":"array","items":ID}
TOOLS = [
    tool("spawn_agent", "Create a subagent and asynchronously assign a task. Prepare initial context as text or a context_file in your allowed shared storage. Include an open message range (!messages[ID-]) in a custom context. Copy explicit files into the child's context directory; @./name refers to such a file. Choose whether to share the project's or parent's workspace, not the parent's attachment directory. The task is a text message. Set fork_history to copy your selected history and context; through_message is an optional inclusive message ID.", {
        "title":STRING,"task":STRING,"context":STRING,"context_file":STRING,"files":{"type":"object","additionalProperties":STRING},
        "subtype":{"type":["string","null"]}, "shell_subtype":{"type":["string","null"]}, "share_workspace":{"type":"boolean"},"fork_history":{"type":"boolean"},"through_message":ID,"selection":{"type":"object","properties":{"provider":STRING,"model":STRING},"required":["provider","model"],"additionalProperties":False},"effort":STRING}, ("title","task")),
    tool("send_message","Send an asynchronous message to your parent or a child. A reply is not required.",{"to":ID,"text":STRING},("to","text")),
    tool("answer_question","Answer a question sent by a related agent using its question ID.", {"to":ID,"question_id":STRING,"text":STRING},("to","question_id","text")),
    tool("agents","List your parent and children, including their current states.",{}),
    tool("wait","Suspend execution until all specified children finish, or until the next message if omitted. Already completed children satisfy the condition.",{"agents":IDS}),
    tool("question","Ask the parent (or user for a main agent) and wait for an answer.",{"text":STRING,"options":{"type":"array","items":STRING}},("text",)),
    tool("cancel_agent","Cancel a child agent's current task, not its history.",{"id":ID},("id",)),
    tool("shell_create","Allocate another isolated shell with the same approved storage scope, or no shared mounts. Returns its handle.",{"title":STRING,"shared":{"type":"boolean"},"subtype":{"type":["string","null"]}},("title",)),
    tool("shell_sleep_policy","Get or set an owned shell’s sleep policy: idle (default; sleep after a grace period), keep_awake (stay running), or immediate (skip the grace period). The shell applies its policy after handling a request. Sleeping stops detached processes.",{"policy":{"type":"string","enum":["keep_awake","idle","immediate"],"description":"Sleep policy to store in the shell; omit to read the current policy."},"instance":{"type":"string","description":"Optional additional shell handle allocated to this agent; omission uses its dedicated shell."}}),
]

def dispatch(name, args, parent, cancellation, *, response_event=None):
    schema = next((t["parameters"] for t in TOOLS if t["name"] == name),None)
    if schema is None or not isinstance(args,dict) or set(args)-set(schema["properties"]) or not set(schema["required"]) <= set(args):
        return {"error":"invalid_tool_arguments"}
    if name == "wait":
        ids = args.get("agents")
        if set(args) - {"agents"} or (ids is not None and (not isinstance(ids,list) or any(type(x) is not int for x in ids))):
            return {"error":"invalid_wait"}
        if ids:
            children = service("agent-manager", {"op":"agents"}, cancellation=cancellation)
            if "error" in children:
                return children
            if not set(ids) <= {a["id"] for a in children["ok"] if a["relation"] == "child"}:
                return {"error":"invalid_wait"}
        return {"ok":{"wait":{"agents":ids or [], "kind":"children" if ids else "message"}}}
    request = {**args, "op":name}
    if name != "spawn_agent":
        return service("agent-manager", request, parent=parent, cancellation=cancellation)
    task = request.pop("task")
    if not isinstance(task,str) or not task.strip():
        return {"error":"invalid_task"}
    prepared = service("agent-manager", request, parent=parent, cancellation=cancellation)
    if "error" in prepared:
        return prepared
    child = prepared["ok"]
    if response_event is not None:
        allowed = rpc("activity_allow_child", parent=response_event, to=child["target"])
        if "error" in allowed:
            return allowed
    assigned = service("agent-manager", {"op":"assign_task", "to":child["id"], "text":task,
                       "response_parent":response_event}, parent=parent, cancellation=cancellation)
    return assigned if "error" in assigned else {"ok":child["id"]}
