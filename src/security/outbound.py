"""Conservative checks for visible outbound transfer and publication commands.
Not a network sandbox: arbitrary scripts/obfuscation still need egress controls.
"""
import re


def _visible_upload(command):
    text=command.replace("\\","/")
    # curl/wget options are case-sensitive: -T uploads; -t does not.
    if re.search(r"\b(?:curl|wget)(?:\.exe)?\b",text,re.I):
        if re.search(r"(?:^|\s)[\"']?-[A-Za-z]*[dFT]",text):return True
        if re.search(r"(?:^|\s)(?:-[A-Za-z]*[dFT]|--(?:data(?:-[\w-]+)?|form(?:-string)?|json|upload-file|post-data|post-file|body-data|body-file))(?:\b|[=\s])",text):return True
        if re.search(r"(?:--(?:request|method)(?:[=\s]+)|-X\s*)[\"']?(?:POST|PUT|PATCH|DELETE)\b",text,re.I):return True
    patterns=[
        r"\b(?:scp|sftp|ftp|lftp|rsync)(?:\.exe)?\b", # transfers; direction may depend on flags
        r"\bgit(?:\.exe)?\b[^;&|\n]*\bpush\b",
        r"\b(?:npm|pnpm|yarn|cargo|gem|dotnet)(?:\.exe)?\b[^;&|\n]*\b(?:publish|push)\b",
        r"\b(?:twine|docker)(?:\.exe)?\b[^;&|\n]*\b(?:upload|push)\b",
        r"\bgh(?:\.exe)?\s+(?:release\s+(?:upload|create)|gist\s+create|api\b)",
        r"\baws(?:\.exe)?\b[^;&|\n]*\b(?:s3|s3api)\b[^;&|\n]*\b(?:cp|sync|put-object|upload-part)\b",
        r"\b(?:gsutil|rclone|azcopy)(?:\.exe)?\b[^;&|\n]*\b(?:cp|copy|sync|move)\b",
        r"\baz(?:\.exe)?\s+storage\b[^;&|\n]*\bupload(?:-batch)?\b",
        r"\b(?:Invoke-WebRequest|Invoke-RestMethod|Start-BitsTransfer|iwr|irm|curl|wget)(?:\.exe)?\b[^;&|\n]*(?:-Method\s+[\"']?(?:Post|Put|Patch|Delete)|-(?:Body|InFile|TransferType)\b)",
        r"(?:\b(?:requests|httpx|urllib|aiohttp)\s*\.|\b(?:import|from)\s+(?:requests|httpx|urllib|aiohttp)\b|\bfetch\s*\(|\bXMLHttpRequest\b)", # inline network code is ambiguous
        r"\bssh(?:\.exe)?\b", # remote commands/stdin can publish files
    ]
    return any(re.search(pattern,text,re.I) for pattern in patterns)


def requires_upload_approval(command):
    from src.security.shell_syntax import inspection_commands, ShellSyntaxError
    try:
        commands, _ = inspection_commands(command)
    except ShellSyntaxError:
        # Unsupported syntax is gated by PermissionChecker as high risk.
        # Preserve explicit outbound labels without pretending to parse it.
        return _visible_upload(command)
    return any(_visible_upload(" ".join(node.argv)) for node in commands)
