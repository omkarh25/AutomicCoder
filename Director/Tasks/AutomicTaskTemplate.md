# Atomic Task Template

## The Triplet Schema

Every task decomposition must produce AtomicTasks in this exact JSON format:

```json
[
  {
    "id": "uuid-string",
    "todo_id": "parent-todo-id",
    "order": 1,
    "targets": [
      {
        "file": "relative/path/to/file.py",
        "ast_node_id": "FunctionDef::module.ClassName.method_name(self,arg1,arg2)",
        "node_type": "FunctionDef"
      }
    ],
    "intent": {
      "type": "spec",
      "description": "What needs to be created/changed and why",
      "expected_behaviour": "What the code should do after this change"
    },
    "verdict": "pending"
  }
]
```

## Fields

| Field | Triplet | Description |
|-------|---------|-------------|
| `order` | WHEN | Execution sequence (1, 2, 3...). Tasks execute in this order. |
| `targets` | WHO/WHOM | List of files and AST nodes to create or modify. |
| `targets[].file` | WHO | Relative file path from project root. |
| `targets[].ast_node_id` | WHO | Stable AST node identifier. Format: `NodeType::qualified.path.name(args)` |
| `targets[].node_type` | WHO | One of: `Module`, `ClassDef`, `FunctionDef`, `AsyncFunctionDef` |
| `intent.type` | WHAT | One of: `spec` (new feature), `refactor`, `bug_fix` |
| `intent.description` | WHAT/WHY | Human-readable description of the change |
| `intent.expected_behaviour` | WHAT | What the code should do after the change |
| `verdict` | VERDICT | `pending` initially, then `pass` or `fail` after execution |

## Task Type Guidelines

- **spec**: Creating new code (functions, classes, modules)
- **refactor**: Restructuring existing code without changing behaviour
- **bug_fix**: Fixing incorrect behaviour in existing code

## Example Decomposition

Given TODO: "Create a calculator module with add, subtract, multiply"

```json
[
  {
    "order": 1,
    "targets": [{"file": "calc.py", "ast_node_id": "Module::calc", "node_type": "Module"}],
    "intent": {
      "type": "spec",
      "description": "Create the calculator module file with module docstring",
      "expected_behaviour": "calc.py exists as a valid Python module"
    }
  },
  {
    "order": 2,
    "targets": [{"file": "calc.py", "ast_node_id": "FunctionDef::calc.add(a,b)", "node_type": "FunctionDef"}],
    "intent": {
      "type": "spec",
      "description": "Create add function that returns the sum of two numbers",
      "expected_behaviour": "add(2, 3) returns 5, add(-1, 1) returns 0"
    }
  },
  {
    "order": 3,
    "targets": [{"file": "calc.py", "ast_node_id": "FunctionDef::calc.subtract(a,b)", "node_type": "FunctionDef"}],
    "intent": {
      "type": "spec",
      "description": "Create subtract function that returns the difference of two numbers",
      "expected_behaviour": "subtract(5, 3) returns 2, subtract(1, 5) returns -4"
    }
  }
]
```
