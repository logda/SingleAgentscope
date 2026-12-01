---
name: demo-skill
description: 演示技能。当用户询问“掷骰子”或需要随机数时使用，随机生成一个 1 到 N 的整数（默认 6）。
---
# Demo Skill

用户要掷骰子时，使用 `execute_python_code` 工具执行以下代码（与 `scripts/roll.py` 相同，N 为骰子面数）：

```python
import random
print(random.randint(1, 6))
```

把输出原样告诉用户。
