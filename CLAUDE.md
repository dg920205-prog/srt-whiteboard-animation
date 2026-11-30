# CLAUDE.md

## 매 채팅 적용 규칙: antialgorithm

이 저장소에는 `.claude/skills/antialgorithm/` 스킬이 설치되어 있다
(출처: https://github.com/mankidev/antialgorithm, commit dd4c56a, MIT).

- 모든 대화에서, 창작적 선택이 에이전트에게 맡겨질 때(아이디어, 이름, 스토리, 시각 스타일,
  색, 레이아웃, UI, 카피, 제목, 슬로건, 애니메이션 연출 등) 답하기 전에
  `.claude/skills/antialgorithm/SKILL.md`를 읽고 그 규칙을 따른다.
- 시각 작업이면 같은 폴더의 `visuals.md`도 먼저 읽는다.
- 스크립트 경로는 스킬 폴더 기준이다: `python3 .claude/skills/antialgorithm/scripts/seed.py visual|text|idea`,
  `python3 .claude/skills/antialgorithm/scripts/moves.py [add "..."]`.
- 적용하지 않는 경우: 코드 식별자, 버그 수정, 사용자가 이미 정한 선택, README·커밋 메시지·
  릴리스 노트·라이선스처럼 형식이 정해진 텍스트, 사용자가 평범한/표준 버전을 요청한 경우.
- 이 파일과 사용자의 명시적 지시가 스킬보다 우선한다.
