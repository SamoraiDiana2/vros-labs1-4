# Звіт: лабораторна робота 3. Сервіс у Kubernetes з автомасштабуванням і без нього

**Варіант 21.** Сервіс із ЛР1–ЛР2: чергування лікаря, ресурс `/shifts`
([REPORT.md](REPORT.md), [REPORT-LAB2.md](REPORT-LAB2.md)).

| Параметр варіанта | Значення |
|---|---|
| R, найбільша кількість реплік | 3 |
| Кластер | k3d: 1 вузол server + 2 agent |
| `requests.cpu` / `limits.cpu` | 500m / 1 |
| `limits.memory` | 768Mi |
| Цільове використання CPU для HPA | 50 % |
| Рівень стрибка | min(2,5·X(1), 1,5·X(R)) |
| Розмір пулу зʼєднань | 5 (з варіанта ЛР2) |
| Додаткова вимога | Д1: `topologySpreadConstraints` по двох робочих вузлах |

Запуск: [RUN-LAB3.md](RUN-LAB3.md). Детальна інструкція і перевірки: [HOWTO-LAB3.md](HOWTO-LAB3.md).
Сирі дані: `results/lab3/`. Протокол перевірки стенду: [results/lab3/checks.md](results/lab3/checks.md).
