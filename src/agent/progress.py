"""Detect repeated observations and tool cycles within one user turn."""

import hashlib
import json
import re


class ProgressGuard:
    READ_TOOLS = {"read_file", "git_diff", "list_files", "search_files", "glob",
                  "web_fetch", "web_search"}
    BOOKKEEPING = {"todo_write", "todo_update"}

    def __init__(self):
        self.seen = set()
        self.last_read_observation = {}
        self.stalled_rounds = 0
        self.script_probes = {}
        self.protocol_errors = {}
        self.cycle_history = []
        self.last_cycle_outcome = {}
        self.file_states = {}

    @staticmethod
    def _repetitions(history):
        # A bounded suffix detects ABAB and longer periods; single-call repeats
        # remain covered by existing detectors. Compare results as well as calls.
        for period in range(2, 5):
            block = history[-period:]
            if len(block) != period or len(set(block)) < 2:
                continue
            if len(history) >= period * 3 and history[-period * 3:] == block * 3:
                return 3
        for period in range(2, 5):
            block = history[-period:]
            if len(block) == period and len(set(block)) >= 2 and history[-period * 2:] == block * 2:
                return 2
        return 0

    def _observe_cycles(self, results):
        decision = None
        for _, name, args, content, _ in results:
            # Bookkeeping and acquiring/releasing a lease are not evidence of
            # progress. Protocol errors retain their existing dedicated budget.
            if name in self.BOOKKEEPING or getattr(content, "error_code", None) == "PREPARE_REQUIRED":
                continue
            if name in {"edit_file", "write_file"} and args.get("action", "apply") in {"prepare", "release"}:
                continue
            call = json.dumps([name, args], sort_keys=True, ensure_ascii=True)
            if getattr(content, "error_code", None) == "REPEATED_CALL" and call in self.last_cycle_outcome:
                # A rejected duplicate is the same attempted observation, not progress.
                outcome = self.last_cycle_outcome[call]
            else:
                outcome = json.dumps([str(content), getattr(content, "is_error", False),
                                      getattr(content, "error_code", None),
                                      getattr(content, "file_state", None)], ensure_ascii=True)
                self.last_cycle_outcome[call] = outcome
            self.cycle_history.append((call, hashlib.sha256(outcome.encode()).hexdigest()))
            self.cycle_history = self.cycle_history[-24:]
            repeats = self._repetitions(self.cycle_history)
            state = getattr(content, "file_state", None)
            if state is not None and name in {"edit_file", "write_file"} and not getattr(content, "is_error", False):
                history = self.file_states.setdefault(args.get("path", ""), [])
                history.append(state)
                del history[:-24]
                repeats = max(repeats, self._repetitions(history))
            if repeats >= 3:
                return "finalize"
            if repeats == 2:
                decision = "cycle_warn"
        return decision

    def observe(self, results):
        """Return a warning or request a final answer after repeated read rounds.

        Arguments AND content identify an observation: a new range or changed
        file is progress. A possible mutation resets the observation epoch.
        Todo updates neither count as evidence nor mask repeated reads.
        """
        cycle_decision = self._observe_cycles(results)
        if cycle_decision == "finalize":
            return cycle_decision
        # Successful prepare calls must not erase repeated protocol mistakes.
        for _, name, args, content, _ in results:
            if getattr(content, "error_code", None) == "PREPARE_REQUIRED":
                path = args.get("path", "")
                self.protocol_errors[path] = self.protocol_errors.get(path, 0) + 1
                if self.protocol_errors[path] >= 5:
                    return "finalize"
                if self.protocol_errors[path] == 3:
                    return "protocol_warn"
        # Changing stdin does not make another isolated probe a new workflow.
        # Match only Python script invocations fed through a pipe, not arbitrary
        # shell commands (which may have real side effects).
        for _, name, args, _, _ in results:
            if name != "run_shell" or not isinstance(args, dict):
                continue
            command = args.get("command", "")
            match = re.search(r'\|\s*(?:python(?:3(?:\.\d+)?)?(?:\.exe)?)\s+([\w./\\-]+\.py)(?:\s|$)', command, re.I)
            if match:
                script = match.group(1)
                self.script_probes[script] = self.script_probes.get(script, 0) + 1
                if self.script_probes[script] >= 8:
                    return "finalize"
                if self.script_probes[script] == 4:
                    return "probe_warn"
        if any(name not in self.READ_TOOLS | self.BOOKKEEPING
               for _, name, _, _, _ in results):
            if any(name in {"edit_file", "write_file"} and not getattr(content, "is_error", False)
                   and args.get("action", "apply") == "apply"
                   for _, name, args, content, _ in results):
                self.script_probes.clear()
            self.seen.clear()
            self.last_read_observation.clear()
            self.stalled_rounds = 0
            return cycle_decision
        observations = set()
        for _, name, args, content, _ in results:
            if name in self.READ_TOOLS:
                call = json.dumps([name, args], sort_keys=True, ensure_ascii=False)
                value = str(content)
                if getattr(content, "error_code", None) == "REPEATED_CALL":
                    # A rejected duplicate did not reveal fresh evidence.
                    observation = self.last_read_observation.get(call, value)
                else:
                    # StaleReadDetector prefixes an increasing counter to the same bytes.
                    value = re.sub(r"^WARNING: [\w_]+ returned identical content \d+x\. "
                                   r"Do NOT repeat this read; proceed directly with your edit or answer\.\n\n",
                                   "", value)
                    observation = value
                    self.last_read_observation[call] = observation
                key = json.dumps([name, args, observation], sort_keys=True, ensure_ascii=False)
                observations.add(hashlib.sha256(key.encode("utf-8")).digest())
        if not observations:
            return cycle_decision
        if observations - self.seen:
            self.stalled_rounds = 0
        else:
            self.stalled_rounds += 1
        self.seen.update(observations)
        if self.stalled_rounds >= 5:
            return "finalize"
        if self.stalled_rounds == 3:
            return "warn"
        return cycle_decision
