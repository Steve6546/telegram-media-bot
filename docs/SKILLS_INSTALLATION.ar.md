# تقرير حالة المهارات

تم فحص التثبيت السابق واستكمال التحقق يوم 2026-12-28. لم يُكرر تثبيت المهارات الموجودة ولم تُستبدل.

من أصل 59 مهارة مطلوبة، توجد ملفات SKILL.md صالحة لـ 49 مهارة، وتبقى 10 مهارات يتعذر الوصول إلى مستودعها.

## المتطلبات وطريقة التثبيت

- Node.js v26.14.0، npm 11.21.3، Git 2.56.1.windows.2 موجودة.
- المهارات العامة لـ Claude Code في `C:/Users/dlwta/.claude/skills/<name>/SKILL.md`.
- التثبيت السابق عبر Agent Skills CLI موثق في `C:/Users/dlwta/.agents/.skill-lock.json`؛ فُحصت ملفات المصدر عند commit المثبت باستخدام GitHub API.
- مهارات l-mb موجودة كنسخ مستقلة وفق خيار Copy الرسمي في README. لم يُعد تشغيل install-symlinks.sh لأنه ينقل مجلد المهارات الموجود بكامله ويعيد بناءه. النسخ يحافظ على باقي المهارات ويعمل على Windows.
- Superpowers 6.1.0 مثبتة ومفعلة في نطاق المستخدم عبر `superpowers@claude-plugins-official`؛ تأكد ذلك بـ `claude plugin list`.
- شُغّل `npx --yes skills list` (لا مهارات خاصة بالمشروع)، و`npx --yes skills list --global --agent claude-code` للتحقق من النطاق الصحيح.
- محاولة CLI للوصول إلى Aztech-1729 فشلت؛ وGitHub API أعاد HTTP 404 بالتهجئتين الكبيرتين والصغيرتين. نتائج البحث القديمة لا تكفي لإثبات وجود المصدر حالياً. لا يمكن الجزم إن كان محذوفاً أم خاصاً؛ لم تُثبت بدائل غير موثقة.
- المهارة الإضافية py-test-quality موجودة أيضاً. احتُفظ بمهارات review وsecurity-best-practices وgh-fix-ci وyeet في أماكنها الأصلية.
- افتح جلسة Claude Code جديدة كي يكتشف أي إضافات؛ لم تُوقف الجلسات العاملة أو تُعد تشغيلها قسراً.

## التفاصيل حسب المستودع

### [1y33/python-skills](https://github.com/1y33/python-skills)

| المهارة | الحالة | مسار التثبيت |
|---|---|---|
| `python-dev` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-dev` |
| `python-refactor` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-refactor` |

### [wshobson/agents](https://github.com/wshobson/agents)

| المهارة | الحالة | مسار التثبيت |
|---|---|---|
| `async-python-patterns` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/async-python-patterns` |
| `python-testing-patterns` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-testing-patterns` |
| `python-packaging` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-packaging` |
| `python-performance-optimization` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-performance-optimization` |
| `python-anti-patterns` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-anti-patterns` |
| `python-background-jobs` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-background-jobs` |
| `python-code-style` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-code-style` |
| `python-configuration` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-configuration` |
| `python-design-patterns` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-design-patterns` |
| `python-error-handling` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-error-handling` |
| `python-observability` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-observability` |
| `python-project-structure` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-project-structure` |
| `python-resilience` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-resilience` |
| `python-resource-management` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-resource-management` |
| `python-type-safety` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/python-type-safety` |
| `uv-package-manager` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/uv-package-manager` |

### [nyxandro/telegram-bot-development-skill](https://github.com/nyxandro/telegram-bot-development-skill)

| المهارة | الحالة | مسار التثبيت |
|---|---|---|
| `telegram-bot-development` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/telegram-bot-development` |

### [Aztech-1729/telegram-skills](https://github.com/Aztech-1729/telegram-skills)

| المهارة | الحالة | مسار التثبيت |
|---|---|---|
| `telegram-bot-aiogram` | تعذر التثبيت: المصدر HTTP 404 | `C:/Users/dlwta/.claude/skills/telegram-bot-aiogram` |
| `telegram-bot-advanced-features` | تعذر التثبيت: المصدر HTTP 404 | `C:/Users/dlwta/.claude/skills/telegram-bot-advanced-features` |
| `telegram-bot-fundamentals` | تعذر التثبيت: المصدر HTTP 404 | `C:/Users/dlwta/.claude/skills/telegram-bot-fundamentals` |
| `telegram-bot-keyboards-ui` | تعذر التثبيت: المصدر HTTP 404 | `C:/Users/dlwta/.claude/skills/telegram-bot-keyboards-ui` |
| `telegram-bot-rich-messaging` | تعذر التثبيت: المصدر HTTP 404 | `C:/Users/dlwta/.claude/skills/telegram-bot-rich-messaging` |
| `telegram-bot-recipes` | تعذر التثبيت: المصدر HTTP 404 | `C:/Users/dlwta/.claude/skills/telegram-bot-recipes` |
| `telegram-bot-ux` | تعذر التثبيت: المصدر HTTP 404 | `C:/Users/dlwta/.claude/skills/telegram-bot-ux` |
| `telegram-bot-miniapps` | تعذر التثبيت: المصدر HTTP 404 | `C:/Users/dlwta/.claude/skills/telegram-bot-miniapps` |
| `telegram-bot-miniapp-design` | تعذر التثبيت: المصدر HTTP 404 | `C:/Users/dlwta/.claude/skills/telegram-bot-miniapp-design` |
| `telegram-bot-accessibility` | تعذر التثبيت: المصدر HTTP 404 | `C:/Users/dlwta/.claude/skills/telegram-bot-accessibility` |

### [gosukiwi/clean-code-skills](https://github.com/gosukiwi/clean-code-skills)

| المهارة | الحالة | مسار التثبيت |
|---|---|---|
| `clean-code` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/clean-code` |
| `clean-code-reviewer` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/clean-code-reviewer` |
| `clean-code-reviewer-correctness` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/clean-code-reviewer-correctness` |
| `clean-general` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/clean-general` |
| `clean-python` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/clean-python` |
| `clean-python-functions` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/clean-python-functions` |
| `clean-python-modules` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/clean-python-modules` |
| `clean-python-async` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/clean-python-async` |
| `clean-python-error-handling` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/clean-python-error-handling` |
| `clean-python-boundaries` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/clean-python-boundaries` |
| `clean-python-objects-data` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/clean-python-objects-data` |
| `clean-python-tests` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/clean-python-tests` |

### [l-mb/python-refactoring-skills](https://github.com/l-mb/python-refactoring-skills)

| المهارة | الحالة | مسار التثبيت |
|---|---|---|
| `py-refactor` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/py-refactor` |
| `py-security` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/py-security` |
| `py-complexity` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/py-complexity` |
| `py-code-health` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/py-code-health` |
| `py-modernize` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/py-modernize` |
| `py-quality-setup` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/py-quality-setup` |
| `py-git-hooks` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/py-git-hooks` |

### [obra/superpowers](https://github.com/obra/superpowers)

| المهارة | الحالة | مسار التثبيت |
|---|---|---|
| `brainstorming` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/plugins/cache/claude-plugins-official/superpowers/6.1.0/skills/brainstorming` |
| `writing-plans` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/plugins/cache/claude-plugins-official/superpowers/6.1.0/skills/writing-plans` |
| `executing-plans` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/plugins/cache/claude-plugins-official/superpowers/6.1.0/skills/executing-plans` |
| `test-driven-development` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/plugins/cache/claude-plugins-official/superpowers/6.1.0/skills/test-driven-development` |
| `systematic-debugging` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/plugins/cache/claude-plugins-official/superpowers/6.1.0/skills/systematic-debugging` |
| `verification-before-completion` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/plugins/cache/claude-plugins-official/superpowers/6.1.0/skills/verification-before-completion` |
| `requesting-code-review` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/plugins/cache/claude-plugins-official/superpowers/6.1.0/skills/requesting-code-review` |
| `receiving-code-review` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/plugins/cache/claude-plugins-official/superpowers/6.1.0/skills/receiving-code-review` |
| `subagent-driven-development` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/plugins/cache/claude-plugins-official/superpowers/6.1.0/skills/subagent-driven-development` |
| `dispatching-parallel-agents` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/plugins/cache/claude-plugins-official/superpowers/6.1.0/skills/dispatching-parallel-agents` |

### [vercel-labs/agent-skills](https://github.com/vercel-labs/agent-skills)

| المهارة | الحالة | مسار التثبيت |
|---|---|---|
| `vercel-react-best-practices` | موجودة؛ المصدر متحقق | `C:/Users/dlwta/.claude/skills/vercel-react-best-practices` |

## المهارات المطبقة على المشروع

python-dev، async-python-patterns، python-performance-optimization، python-resource-management، clean-code-reviewer-correctness، py-security، telegram-bot-development، systematic-debugging، test-driven-development، verification-before-completion، requesting-code-review، gh-fix-ci، yeet.

قُرئت ملفات SKILL.md قبل الادعاء باستخدامها. تعذر تشغيل المراجع الفرعي بسبب رفض المزود HTTP 403، لذا أُنجزت المراجعة مباشرة ولا يُدّعى اكتمال مراجعة مستقلة. المشروع يستخدم aiogram/aiohttp، ولا يستخدم React أو Next.js أو FastAPI؛ المهارات الخاصة بهذه الأطر لم تطبق على الشيفرة.
