"""Bounded parser for a deliberately small POSIX shell grammar.

This is an approval aid, not an interpreter or a security sandbox. Unsupported
syntax is rejected by the parser and requires explicit approval at the gate.
"""
from dataclasses import dataclass, field
import re


class ShellSyntaxError(ValueError):
    pass


@dataclass
class Word:
    text: str
    dynamic: bool = False
    io_number: bool = False


@dataclass
class Command:
    words: list[Word] = field(default_factory=list)
    redirects: list[tuple[str, Word]] = field(default_factory=list)

    @property
    def argv(self):
        return [word.text for word in self.words]


@dataclass
class ShellProgram:
    pipelines: list[list[Command]]
    substitutions: list["ShellProgram"]


def _lex(source, depth):
    if depth > 12 or len(source) > 32768:
        raise ShellSyntaxError("shell syntax exceeds inspection limit")
    tokens, substitutions = [], []
    i = 0
    while i < len(source):
        ch = source[i]
        if ch in " \t\r":
            i += 1
            continue
        if ch == "#":
            while i < len(source) and source[i] != "\n":
                i += 1
            continue
        if ch in "|&;<>\n(){}":
            op = ch
            if source[i:i+2] in ("||", "&&", ">>", "<<", ">&", "<&", "|&", ";;"):
                op = source[i:i+2]
            if op in ("<<", "|&", ";;", "(", ")", "{", "}"):
                raise ShellSyntaxError(f"unsupported shell operator: {op}")
            tokens.append(op)
            i += len(op)
            continue
        text, quote, dynamic, quoted = [], None, False, False
        while i < len(source):
            ch = source[i]
            if quote is None and ch in " \t\r\n|&;<>(){}":
                break
            if ch == "\\" and quote != "'":
                quoted = True
                i += 1
                if i >= len(source):
                    raise ShellSyntaxError("unfinished escape")
                if source[i] != "\n":
                    if quote == '"' and source[i] not in '$`"\\':
                        text.append("\\")
                    text.append(source[i])
                i += 1
                continue
            if ch in "'\"" and (quote is None or quote == ch):
                quoted = True
                quote = ch if quote is None else None
                i += 1
                continue
            if quote != "'" and ch == "`":
                # Backtick escaping has distinct shell semantics; fail closed.
                raise ShellSyntaxError("backtick substitution requires approval")
            if quote != "'" and ch == "$":
                dynamic = True
                if source[i:i+2] == "$(":
                    if source[i:i+3] == "$((":
                        raise ShellSyntaxError("arithmetic expansion requires approval")
                    start, j, level, inner_quote = i+2, i+2, 1, None
                    while j < len(source):
                        c = source[j]
                        if c == "\\" and inner_quote != "'":
                            j += 2
                            continue
                        if c in "'\"" and (inner_quote is None or inner_quote == c):
                            inner_quote = c if inner_quote is None else None
                        elif inner_quote is None:
                            if c == "(": level += 1
                            elif c == ")": level -= 1
                            if level == 0: break
                        j += 1
                    if level:
                        raise ShellSyntaxError("unfinished command substitution")
                    substitutions.append(parse_shell(source[start:j], _depth=depth+1))
                    text.append(source[i:j+1])
                    i = j+1
                    continue
                if source[i:i+2] == "${":
                    raise ShellSyntaxError("parameter expression requires approval")
            if quote is None and ch in "*?[~":
                dynamic = True
            text.append(ch)
            i += 1
        if quote:
            raise ShellSyntaxError("unclosed quote")
        if not text and i < len(source) and source[i] in "(){}":
            raise ShellSyntaxError("unsupported grouping")
        value = "".join(text)
        io_number = not quoted and value.isdigit() and i < len(source) and source[i] in "<>"
        tokens.append(Word(value, dynamic, io_number))
    return tokens, substitutions


def parse_shell(source: str, *, _depth=0) -> ShellProgram:
    if not isinstance(source, str):
        raise ShellSyntaxError("command must be a string")
    tokens, substitutions = _lex(source, _depth)
    pipelines, pipeline, current = [], [], Command()
    pending = None
    reserved = {"if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac", "function", "select", "!", "[[", "]]"}
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if isinstance(token, Word):
            if not token.io_number:
                current.words.append(token)
            pending = None
        elif token in ("<", ">", ">>", ">&", "<&"):
            if i+1 >= len(tokens) or not isinstance(tokens[i+1], Word):
                raise ShellSyntaxError("missing redirection target")
            current.redirects.append((token, tokens[i+1]))
            i += 1
        else:
            if not current.words and not current.redirects:
                if token == "\n" and pending not in ("|", "&&", "||"):
                    i += 1
                    continue
                raise ShellSyntaxError("missing command around operator")
            pipeline.append(current)
            current = Command()
            if token != "|":
                pipelines.append(pipeline)
                pipeline = []
            pending = token
        i += 1
    if pending in ("|", "&&", "||"):
        raise ShellSyntaxError("unfinished compound command")
    if current.words or current.redirects:
        pipeline.append(current)
    if pipeline:
        pipelines.append(pipeline)
    for chain in pipelines:
        for command in chain:
            if command.words and command.words[0].text in reserved:
                raise ShellSyntaxError("compound shell constructs require approval")
    return ShellProgram(pipelines, substitutions)


def inspection_commands(source):
    """Return parsed commands plus whether syntax/expansion needs approval."""
    program = parse_shell(source)
    commands = [command for pipe in program.pipelines for command in pipe]
    ambiguous = bool(program.substitutions)
    interpreters = {"sh", "bash", "zsh", "dash", "python", "python3", "perl", "ruby", "node"}
    for pipe in program.pipelines:
        for index, command in enumerate(pipe):
            words = command.words + [word for _, word in command.redirects]
            ambiguous |= any(word.dynamic for word in words)
            argv = command.argv
            if argv:
                name = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
                if re.fullmatch(r"python\d+(?:\.\d+)*", name):
                    name = "python"
                ambiguous |= "=" in argv[0] or name in {"eval", "exec", "env", "command", "builtin", "source", ".", "timeout", "xargs", "time", "nohup", "nice", "stdbuf", "busybox", "doas", "alias"}
                ambiguous |= name in {"sh", "bash", "zsh", "dash"}
                ambiguous |= index > 0 and name in interpreters
                ambiguous |= name in interpreters and any(
                    arg.startswith("--eval") or
                    (arg.startswith("-") and not arg.startswith("--") and any(c in arg[1:] for c in "ce"))
                    for arg in argv[1:]
                )
    return commands, bool(ambiguous)
