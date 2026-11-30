### готовність
`GET /healthz`
→ **200**
```json
{"status":"ok"}
```

### створення
`POST /shifts`
```json
{
  "doctor": "Smith",
  "department": "cardiology",
  "shift_date": "2026-09-10",
  "beginning_time": "18:00",
  "duration_hours": 8,
  "shift_type": "night"
}
```
→ **201**
```json
{"doctor":"Smith","department":"cardiology","shift_date":"2026-09-10","beginning_time":"18:00","duration_hours":8,"shift_type":"night","id":101}
```

### 400: тривалість чергування 3 години
`POST /shifts`
```json
{
  "doctor": "Smith",
  "department": "cardiology",
  "shift_date": "2026-09-10",
  "beginning_time": "18:00",
  "duration_hours": 3,
  "shift_type": "night"
}
```
→ **422**
```json
{"detail":[{"type":"value_error","loc":["body","duration_hours"],"msg":"Value error, очікується від 4 до 24","input":3,"ctx":{"error":{}}}]}
```

### 400: тривалість чергування 27 годин
`POST /shifts`
```json
{
  "doctor": "Smith",
  "department": "cardiology",
  "shift_date": "2026-09-10",
  "beginning_time": "18:00",
  "duration_hours": 27,
  "shift_type": "night"
}
```
→ **422**
```json
{"detail":[{"type":"value_error","loc":["body","duration_hours"],"msg":"Value error, очікується від 4 до 24","input":27,"ctx":{"error":{}}}]}
```

### перелік
`GET /shifts?limit=5`
→ **200**
```json
{"items":[{"doctor":"Tompson","department":"therapeutic","shift_date":"2025-10-09","beginning_time":"12:17","duration_hours":19,"shift_type":"day","id":1},{"doctor":"Peterson","department":"oncology","shift_date":"2025-08-23","beginning_time":"12:41","duration_hours":15,"shift_type":"day","id":2},{"doctor":"Smith","department":"therapeutic","shift_date":"2024-09-09","beginning_time":"14:27","duration_hours":16,"shift_type":"day","id":3},{"doctor":"Smith","department":"surgery","shift_date":"2025-03-30","beginning_time":"11:37","duration_hours":17,"shift_type":"day","id":4},{"doctor":"Tompson","department":"cardiology","shift_date":"2024-05-09","beginning_time":"03:29","duration_hours":15,"shift_type":"night","id":5}],"total":101,"limit":5,"offset":0}
```

### перелік з фільтром department
`GET /shifts?department=surgery&limit=5`
→ **200**
```json
{"items":[{"doctor":"Smith","department":"surgery","shift_date":"2025-03-30","beginning_time":"11:37","duration_hours":17,"shift_type":"day","id":4},{"doctor":"Smith","department":"surgery","shift_date":"2025-12-09","beginning_time":"21:31","duration_hours":11,"shift_type":"night","id":30},{"doctor":"Smith","department":"surgery","shift_date":"2025-03-22","beginning_time":"13:46","duration_hours":19,"shift_type":"day","id":33},{"doctor":"Peterson","department":"surgery","shift_date":"2025-11-23","beginning_time":"01:12","duration_hours":20,"shift_type":"night","id":35},{"doctor":"Peterson","department":"surgery","shift_date":"2026-03-21","beginning_time":"21:52","duration_hours":4,"shift_type":"night","id":37}],"total":23,"limit":5,"offset":0}
```

### 400: limit понад максимум
`GET /shifts?limit=1000`
→ **400**
```json
{"detail":"limit від 1 до 200, offset від нуля"}
```

### за ідентифікатором
`GET /shifts/101`
→ **200**
```json
{"doctor":"Smith","department":"cardiology","shift_date":"2026-09-10","beginning_time":"18:00","duration_hours":8,"shift_type":"night","id":101}
```

### повна заміна
`PUT /shifts/101`
```json
{
  "doctor": "Smith",
  "department": "cardiology",
  "shift_date": "2026-09-10",
  "beginning_time": "13:00",
  "duration_hours": 6,
  "shift_type": "day"
}
```
→ **200**
```json
{"doctor":"Smith","department":"cardiology","shift_date":"2026-09-10","beginning_time":"13:00","duration_hours":6,"shift_type":"day","id":101}
```

### 400: PUT з невалідною тривалістю
`PUT /shifts/101`
```json
{
  "doctor": "Smith",
  "department": "cardiology",
  "shift_date": "2026-09-10",
  "beginning_time": "18:00",
  "duration_hours": 2,
  "shift_type": "night"
}
```
→ **422**
```json
{"detail":[{"type":"value_error","loc":["body","duration_hours"],"msg":"Value error, очікується від 4 до 24","input":2,"ctx":{"error":{}}}]}
```

### 404: PUT неіснуючого
`PUT /shifts/999999999`
```json
{
  "doctor": "Smith",
  "department": "cardiology",
  "shift_date": "2026-09-10",
  "beginning_time": "18:00",
  "duration_hours": 8,
  "shift_type": "night"
}
```
→ **404**
```json
{"detail":"Зміну не знайдено"}
```

### видалення
`DELETE /shifts/101`
→ **204**
```json
(порожнє тіло)
```

### повторне видалення → 404
`DELETE /shifts/101`
→ **404**
```json
{"detail":"Зміну не знайдено"}
```

### GET видаленого → 404
`GET /shifts/101`
→ **404**
```json
{"detail":"Зміну не знайдено"}
```

### запис перед down
`POST /shifts`
```json
{
  "doctor": "Smith",
  "department": "cardiology",
  "shift_date": "2026-09-10",
  "beginning_time": "18:00",
  "duration_hours": 8,
  "shift_type": "night"
}
```
→ **201**
```json
{"doctor":"Smith","department":"cardiology","shift_date":"2026-09-10","beginning_time":"18:00","duration_hours":8,"shift_type":"night","id":102}
```

### після down + up запис на місці (очікуємо 200)
`GET /shifts/102`
→ **200**
```json
{"doctor":"Smith","department":"cardiology","shift_date":"2026-09-10","beginning_time":"18:00","duration_hours":8,"shift_type":"night","id":102}
```

### після down -v + up база порожня (total = 0)
`GET /shifts`
→ **200**
```json
{"items":[],"total":0,"limit":50,"offset":0}
```
