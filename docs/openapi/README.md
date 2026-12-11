# DALM OpenAPI

실행 중인 FastAPI가 제공하는 스키마에서 현재 API와 응답을 확인할 수 있습니다.

- 운영 [Swagger UI](https://dalm-api.duckdns.org/docs) · [OpenAPI JSON](https://dalm-api.duckdns.org/openapi.json)
- 로컬 [Swagger UI](http://localhost:8000/docs) · [OpenAPI JSON](http://localhost:8000/openapi.json)

저장소에 보관된 [정적 OpenAPI 3.1 명세](dalm-openapi.yaml)는 별도로 열람할 수 있습니다. 저장소 루트에서 다음 명령을 실행한 뒤 [정적 Swagger UI](http://localhost:8080/swagger-ui.html)를 엽니다.

```bash
python3 -m http.server 8080 --bind 127.0.0.1 --directory docs/openapi
```
