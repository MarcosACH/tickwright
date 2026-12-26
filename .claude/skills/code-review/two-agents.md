# Review with two sub-agents

Use this only when the user asks for it. In a test on three PRs, it found the same known problems as
one agent and cost about 60% more tokens.

Start a Spec agent and a Standards agent in one message. Give each a fresh context, not a fork. Wait
for both reports.

Give **both** agents:

- The absolute path of the checkout to read, the head SHA, the diff command and the touched modules.
- The issue and parent PRD text. The Standards agent needs it only to know what is deferred.
- The optimization axis, and on a re-review the earlier findings with their status.
- The finding format and severity table from [SKILL.md](SKILL.md) step 5.
- This text: "Do this review yourself. Do not call `/code-review` or start other agents. Do not edit
  the checkout, change git state or post anything. You may run code to prove a finding. Put scratch
  files outside the repo. Leave out the IDs. Cite the exact line for each finding. If you cannot, drop
  the finding. Skip what ruff and mypy already catch."

Give the **Spec** agent the Spec check from `SKILL.md` step 3.

Give the **Standards** agent the absolute paths of [standards.md](standards.md) and
[smells.md](smells.md), and the list of ADRs. Tell it to read both files and follow them.

A report is a lead, not a fact. Confirm each finding as step 4 says.
