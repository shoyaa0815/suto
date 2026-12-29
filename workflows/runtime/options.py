from dataclasses import asdict

from .context import ExecutionLimits, READ_ONLY_WORKSPACE_TOOLS
from mcp_integration.job_policy import validate_pin


def validate_options(options: dict | None) -> dict:
    options = dict(options or {})
    allowed = {'retrieval', 'subtasks', 'sandbox', 'max_tokens', 'max_tool_calls',
               'max_elapsed_seconds', 'max_changed_files', 'mcp_selection', 'code_question'}
    if options.keys() - allowed:
        raise ValueError('unknown job options: ' + ', '.join(sorted(options.keys() - allowed)))
    for name in ('retrieval', 'subtasks'):
        if name in options and type(options[name]) is not bool:
            raise ValueError(f'{name} must be a boolean')
    if 'code_question' in options:
        code = options['code_question']
        folder_identity = code.get('folder_identity', [0, 0]) if isinstance(code, dict) else None
        if (options.keys() - {'code_question', 'sandbox'}
                or options.get('sandbox', 'process') != 'process' or not isinstance(code, dict)
                or not {'model', 'tools'} <= code.keys() <= {'model', 'tools', 'think', 'folder_identity'}
                or not isinstance(folder_identity, list) or len(folder_identity) != 2
                or any(type(part) is not int or part < 0 for part in folder_identity)
                or type(code.get('think', False)) is not bool
                or not isinstance(code['model'], str) or not code['model'].strip()
                or len(code['model']) > 256 or "\x00" in code['model']
                or not isinstance(code['tools'], list) or not code['tools']
                or any(not isinstance(tool, str) or tool not in READ_ONLY_WORKSPACE_TOOLS
                       for tool in code['tools'])
                or len(code['tools']) != len(set(code['tools']))):
            raise ValueError('invalid SuCode job options')
    if 'mcp_selection' in options:
        validate_pin(options['mcp_selection'])
    if options.get('sandbox', 'process') not in {'process', 'bwrap'}:
        raise ValueError('sandbox must be process or bwrap')
    defaults = asdict(ExecutionLimits())
    for key in allowed & defaults.keys():
        if key in options and (type(options[key]) is not int or not 1 <= options[key] <= defaults[key]):
            raise ValueError(f'{key} must be an integer between 1 and {defaults[key]}')
    return options


def job_limits(job) -> ExecutionLimits:
    return ExecutionLimits(**{key: value for key, value in job.options.items()
                              if key.startswith('max_')})


def validate_selection_options(options: dict | None) -> dict:
    """New definition/schedule storage permits selection metadata only."""
    validated = validate_options(options)
    if validated.keys() - {'mcp_selection'}:
        raise ValueError('automation/schedule options accept only MCP selection metadata')
    return validated
