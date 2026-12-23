# Code smells

A smell is a sign that code will be hard to change. It is not proof that the code is wrong.

This is the one smell list in the repo. `/code-review` checks a whole diff against it. `/tdd` uses it
after each green.

## Before you call it a smell

- **A documented repo rule wins.** If an ADR, `CLAUDE.md` or `docs/agents/invariants.md` asks for the
  shape, it is not a smell. A seam with two implementations is the usual case.
- **Read every place you cite.** Two blocks that look alike but change for different reasons are not
  duplicates.
- **The fix must make the next change easier.** If it only moves the problem somewhere else, drop it.

## The list

| Smell | What it is | How to fix it |
| ----- | ---------- | ------------- |
| Duplicated logic | The same rule is written in two places. A fix to one can miss the other. | Move the rule into one function and call it from both. |
| Long function | One function does several jobs, so you must read all of it to change one. | Give each job its own private helper. Keep the tests on the public interface. |
| Unclear name | You must read the body to learn what the name means. | Rename it, using a term from `CONTEXT.md`. If no name fits, split the thing. |
| Feature envy | A function works mostly with another object's data. | Move the function to the object that owns the data. |
| Data clump | The same few values always travel together. | Put them in one frozen dataclass. |
| Primitive obsession | A plain `str` or `Decimal` carries a domain rule that each caller must remember. | Make a small value type that checks the rule once. |
| Repeated branching | The same `if` or `match` on a kind appears in several places. | Decide once, in one lookup or on the type itself. |
| Scattered change | One small change needs edits in many modules. | Bring the parts that change together into one module. |
| Mixed reasons | One module changes for unrelated reasons. | Split it, one reason per module. |
| Speculative code | A parameter, hook or layer that nothing uses yet. | Delete it. Add it when something needs it. |
| Shallow module | A class or function that mostly passes calls on. Its interface is as big as its body. | Call the target directly, or move real work behind the interface. |
| Message chain | A caller walks through several objects, like `a.b.c.d`. | Ask the first object for the result. |

The idea of the list comes from Martin Fowler's _Refactoring_.
