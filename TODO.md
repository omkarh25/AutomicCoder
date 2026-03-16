# AutomicCoder — TODO

## POC v0.1 — Simple Test Tasks

- [ ] Create `output/calc.py` — A simple calculator module with functions: `add(a, b)`, `subtract(a, b)`, `multiply(a, b)`, `divide(a, b)`. Each function should have proper docstrings and type hints. The divide function should handle division by zero with a ValueError.

- [ ] Create `output/test_calc.py` — Pytest test file for the calculator module. Write tests for all four operations including edge cases: adding negatives, subtracting to negative, multiplying by zero, dividing by zero.

- [ ] Create `output/greet.py` — A greeting module with: `hello(name: str) -> str` that returns "Hello, {name}!", `farewell(name: str) -> str` that returns "Goodbye, {name}!", and `formal_greeting(first: str, last: str, title: str = "Mr") -> str` that returns "{title}. {last}, welcome!".


I got two more ideas:
1. Escation Delegation Ladder:
I see the core functionality of AutomicCoder this way:
 
 A. MD files: These are the brain of this app. They direct and guide the coding process.
 - TODO.md: Raw task list
 - Direction.md: The plan making guide
 - DevelopmentManagement.md: The plan refinement guide
 - Director/Tasks/AutomicTaskTemplate.md: The plan execution guide
 
 B. JSON files: These are the dynamic parts of the coding process.
 -  plan_{plan_name}.json: Created by first refinement using directions.md
 -  task_{task_name}.json: Created by second refinement using developmentmanagement.md
-  atomic_{atomic_name}.json: Created by third refinement using automic_task_template.md

C. DB: Crystallized plans, tasks, and atomic tasks.

I want to be able to create upto 3 plans and 3 tasks(configurable), anything beyond that should be escalated all the back to TODO.md

The json parts should be modular enough to be moved within the json system(the actual execution system)

We should also have auto atoms like (committing, pushing, etc), which form the part of the processes without llm requirement. The boundaries need to set clearly.

2. DirectorAgent for CI/CD:

We should have a directorAgent.md file with a suitable LLM agent to manage the project. The role is very simple. Monitor and fill the TODO.md autonomously. He should use the long term plan in directiorAgent.md to fill the TODO.md. Monitor the logs, db and git commits to fill the TODO.md as per directions. Ofcourse, each behaviour configurable

Kinda inspired by autoresearcher project.