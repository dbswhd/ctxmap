# samples

`ctxmap`의 실제 출력 예시다. 모두 `samples/make_samples.py`가 임시 디렉터리에 만드는 작은
데모 프로젝트(`tiny-service`, key=value 페이로드를 저장하는 14개 파일짜리 서비스)에서 뽑았다.

| 파일 | 명령 |
| --- | --- |
| `01-map.txt` | `ctxmap map --budget 1200` |
| `02-focus.txt` | `ctxmap focus handle --budget 1800` |
| `03-find.txt` | `ctxmap find "handle" --budget 1800` |

다시 만들려면 저장소 루트에서:

```bash
python samples/make_samples.py
```

스크립트는 데모 프로젝트를 `$TMPDIR/ctxmap-demo/tiny-service`에 새로 만들고(짧은 git 이력 포함),
같은 자리에서 `01`~`03`을 다시 쓴 뒤, README가 인용하는 나머지 출력(유틸 필터, stats, 작업 트리)을
화면에 찍는다. 따라서 `samples/`의 출력은 특정 저장소의 코드가 아니라 이 데모의 코드만 담는다.
