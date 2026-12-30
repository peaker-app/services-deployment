# services-deployment

Stack local de Peaker con Docker Compose: los cuatro microservicios, sus bases de datos,
RabbitMQ, el gateway y el portal web. Ver `.claude/docs/DESIGN.md` §10.

## Puesta en marcha

Las credenciales viven en `config/*.env`, que **no se versionan** (`.gitignore`, regla
innegociable 8). Lo versionado son las plantillas `config/*.env.example`:

```bash
cd config
for f in *.env.example; do cp -n "$f" "${f%.example}"; done
```

Completar en cada `.env` los valores vacíos: usuarios y contraseñas de las bases de datos,
credenciales de RabbitMQ, `AuthToken__PrivateKeyPem` y las de Cloudinary. El correo de confirmación
no necesita ninguna credencial en local: sale por SMTP contra el contenedor `mailpit`. Después:

```bash
docker compose up -d
```

Perfiles opcionales, que no se levantan en el día a día:

```bash
docker compose --profile ingestion up -d peak-ingestion   # ingesta de Wikidata (y opentopodata)
docker compose --profile quality up -d sonarqube          # SonarQube en :9000
```

| Servicio | Puerto host |
|---|---|
| ingress (nginx) → portal web | 3000 |
| gateway | 8080 |
| auth · account · peak · ascent · social | 8081 · 8082 · 8083 · 8084 · 8085 |
| `db-auth-service` · `db-account-service` (MySQL) | 3307 · 3308 |
| `db-peak-service` · `db-ascent-service` · `db-social-service` (PostgreSQL) | 5433 · 5434 · 5435 |
| RabbitMQ (AMQP · management) | 5672 · 15672 |
| Mailpit (SMTP · bandeja de entrada) | 1025 · 8025 |

**Todos esos puertos se publican en `127.0.0.1`, no en `0.0.0.0`.** El único que escucha en todas
las interfaces es el del `ingress`. La regla innegociable 6 —«todo pasa por el gateway»— no la
garantiza la aplicación: quien alcance la red interna se salta el rate limiting, las cabeceras de
seguridad y el correlation ID, y `peak-service` no tiene ni autenticación ni límite propio
(`ARCHITECTURE.md` §11, hallazgo S-10). Fuera de desarrollo local solo se publican las cinco bases
de datos, en `127.0.0.1`, para administrarlas por túnel SSH.

El portal se sirve **detrás de un ingress nginx**, no directamente: `web` deja de publicar el 3000 y
lo publica `ingress`, que fija `X-Forwarded-For` con la IP real del visitante. Sin esa cabecera el
gateway ve siempre la IP del contenedor `web` y su rate limiting se convierte en un único cubo
compartido por todo el portal (`DESIGN.md` §3.2). La URL de acceso no cambia:
<http://localhost:3000>.

Los correos de confirmación de cuenta no salen a internet en local: `auth-service` los envía a
`mailpit`, y se leen en <http://localhost:8025>. En producción la misma implementación apunta al
relay autenticado de OVH cambiando `EmailConfirmation__Smtp__*` (`DESIGN.md` §4.6).

## Desplegar en producción: TLS y entorno `Production`

Producción se levanta con **el fichero base más un overlay**, nunca con el base a secas:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d   # producción
docker compose up -d                                                    # desarrollo, sin cambios
```

`docker-compose.prod.yml` hace cuatro cosas: pone los cinco servicios en
`ASPNETCORE_ENVIRONMENT=Production` mediante `environment:`, que tiene precedencia sobre `env_file:`
—así los `config/*.env` siguen siendo los de desarrollo y no hay dos juegos que mantener—; despublica
todos los puertos del host salvo el 80 y el 443 del `ingress` y los de las cinco bases de datos,
estos solo en `127.0.0.1`; aparca `mailpit` bajo el perfil `dev-mail`; y añade `certbot` con su
volumen de certificados.

Las bases de datos siguen publicadas en el loopback del VPS para administrarlas desde DBeaver o
cualquier cliente por túnel SSH: el túnel apunta a `localhost` del VPS, en el 3307 (auth) o el 3308
(account) para MySQL y en el 5433 (peak), el 5434 (ascent) o el 5435 (social) para PostgreSQL. Sin
publicar, el túnel abre el canal contra un puerto vacío y el driver falla al leer la primera
respuesta (`Communications link failure … read 0 bytes` en MySQL). Escuchar en `127.0.0.1` no las
expone a internet: las reglas que Docker escribe en iptables solo abren lo publicado en `0.0.0.0`.

Poner `Production` **apaga Swagger** en los cuatro servicios y en el gateway, **exige**
`AuthToken__PrivateKeyPem` en `auth-service` —sin ella cada reinicio firmaría con una clave distinta
e invalidaría los tokens vivos— y **exige** que el SMTP vaya cifrado y autenticado. Las tres son
validaciones con `ValidateOnStart`: el flag y los secretos se ponen en el mismo despliegue, no en dos.

### Antes de empezar

- Registros `A` para `<dominio>` y `api.<dominio>` apuntando a la IP del VPS, **propagados**. La
  validación de Let's Encrypt entra desde internet resolviendo por DNS público: esto no se puede
  probar en local. Comprobar con `dig +short <dominio>` y `dig +short api.<dominio>`.
- Puertos **80 y 443 abiertos** (`sudo ufw status` y, si está activado, el Network Firewall del panel
  de OVH). El 80 **no se puede cerrar después**: se necesita en cada renovación.
- `services-deployment/.env` creado a partir de `.env.example`, con `PEAKER_DOMAIN`,
  `PEAKER_API_DOMAIN`, `NEXT_PUBLIC_SITE_URL`, los `LEGAL_*` y, si ya hay proveedor de teselas, las
  dos `NEXT_PUBLIC_MAP_*`.

Hacen falta **dos nombres**, no uno: `GATEWAY_URL` no lleva prefijo `NEXT_PUBLIC_`, así que solo lo
usa el BFF del portal en servidor y el navegador nunca habla con el gateway — pero **la app móvil
sí**, por `VITE_GATEWAY_URL`.

| Nombre | Va a | Lo consume |
|---|---|---|
| `<dominio>` | `web:3000` | el portal, y su BFF por dentro |
| `api.<dominio>` | `gateway:8080` | solo la app móvil |

### Paso 1 — emitir el certificado, en dos tiempos

Hay un problema del huevo y la gallina: nginx no arranca con un bloque `ssl_certificate` que apunte a
un fichero que aún no existe. Por eso la primera emisión se hace con una configuración solo-HTTP, que
es lo que monta `docker-compose.bootstrap.yml`:

```bash
docker compose -f docker-compose.yml -f docker-compose.bootstrap.yml up -d ingress
```

Ese overlay deja el `ingress` sirviendo únicamente `/.well-known/acme-challenge/` en el puerto 80, sin
`depends_on`, de modo que no arrastra ni el portal ni el gateway.

El ensayo **no es opcional**: Let's Encrypt limita a 5 validaciones fallidas por hora, y `--dry-run`
hace el baile completo contra su entorno de pruebas sin gastar cuota real.

```bash
# Ensayo. Si esto falla, el DNS o el puerto 80 no están bien.
docker compose -f docker-compose.yml -f docker-compose.bootstrap.yml \
  run --rm certbot certonly --webroot -w /var/www/certbot \
  -d "$PEAKER_DOMAIN" -d "$PEAKER_API_DOMAIN" \
  --email <correo> --agree-tos --no-eff-email --dry-run

# De verdad: el mismo comando sin --dry-run.
```

Un solo certificado cubre los dos nombres (`-d` repetido). Al terminar existe
`/etc/letsencrypt/live/<dominio>/fullchain.pem` dentro del volumen `certbot-conf`.

**`certbot-conf` es un volumen con nombre a propósito: sobrevive a `docker compose down`.** Sin él,
cada recreación pediría certificados nuevos, y Let's Encrypt corta a los 5 duplicados por semana: te
quedarías sin HTTPS durante días.

### Paso 2 — la cascada de URLs

TLS no es solo el certificado. Hay URLs incrustadas en varios sitios y ninguna se corrige sola:

| Dónde | Variable | A qué |
|---|---|---|
| `config/auth-service.env` | `EmailConfirmation__ConfirmationLinkTemplate` | `https://<dominio>/confirm-email?token={token}` |
| " | `EmailConfirmation__PasswordResetLinkTemplate` | `https://<dominio>/reset-password?token={token}` |
| " | `EmailConfirmation__Smtp__*` | el relay de OVH: `ssl0.ovh.net`, `465`, `SslOnConnect`, con credenciales; `EmailConfirmation__FromAddress` igual al usuario |
| `.env` (raíz) | `NEXT_PUBLIC_SITE_URL` | `https://<dominio>` — **build arg** |
| `peaker-mobile/app/.env` | `VITE_GATEWAY_URL` | `https://api.<dominio>` |
| " | `VITE_SITE_URL` | `https://<dominio>` |

`AUTH_COOKIE_SECURE` no está en esa tabla porque **no hay que tocarla**: vale `false` en
`config/web.env` y el overlay de producción la fuerza a `true`. Existe porque el contenedor sirve un
build de producción de Next, así que `NODE_ENV` vale `production` también en desarrollo; sin la
variable, el stack local marcaría las cookies como `Secure` sobre HTTP. En `http://localhost` cuela
—los navegadores lo tratan como origen seguro—, pero rompe el login en cuanto entras por la IP de la
LAN o por `10.0.2.2` desde el emulador de Android.

Las `NEXT_PUBLIC_*` y los `LEGAL_*` son **argumentos de construcción**: Next las incrusta en el bundle
durante `npm run build`. Ponerlas en `config/web.env` no tiene ningún efecto. Cambiarlas obliga a
`docker compose ... build web`, no basta con reiniciar.

### Paso 3 — levantar producción

```bash
docker compose -f docker-compose.yml -f docker-compose.bootstrap.yml down
docker compose -f docker-compose.yml -f docker-compose.prod.yml build web
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

El `ingress` pasa a montar `config/nginx/prod/`, con los dos `server` de 443. La plantilla se rellena
con el script `20-envsubst-on-templates.sh` de la imagen de nginx, que pasa `envsubst` sobre
`/etc/nginx/templates/*.template`; `NGINX_ENVSUBST_FILTER=^PEAKER_` limita la sustitución a nuestras
dos variables, para que `$host`, `$remote_addr` y `$connection_upgrade` lleguen intactos a nginx.

El `command` del `ingress` hace tres cosas, y ninguna es decorativa:

- **Llama al script de plantillas explícitamente.** El `docker-entrypoint.sh` de la imagen solo
  ejecuta `/docker-entrypoint.d/` cuando el comando empieza por `nginx`; con un `command` de
  `/bin/sh` se lo salta, y nginx arranca con su página de bienvenida (`200`, 615 bytes) en lugar de
  la configuración de Peaker. En el overlay de arranque no pasa porque usa el comando por defecto.
- **Borra el `default.conf` de la imagen**, que si no se queda como servidor por defecto del 80 para
  cualquier petición que no traiga nuestro `Host`.
- **Recarga nginx cada 6 h.** nginx **no relee el certificado renovado por su cuenta**, así que sin
  esa recarga seguirías sirviendo el viejo hasta que caduque.

### Paso 4 — verificación

```bash
curl -sI https://<dominio>                    # 200, con Strict-Transport-Security
curl -sI http://<dominio>                     # 308 hacia https
curl -s  https://api.<dominio>/health/ready   # Healthy, y el check `jwks` en verde
curl -sI https://<dominio>/swagger            # 404: Production apaga Swagger
```

La prueba que de verdad cierra el despliegue no es un `curl`: **login en el portal, y comprobar en las
DevTools que `peaker_at` llega con `Secure` y que la sesión sobrevive a recargar la página.** El
portal fija `secure` en función de `NODE_ENV`, que ya vale `production`, así que sobre `http://` el
navegador descarta la cookie en silencio: el login responde 200 y el usuario sigue anónimo.

### Paso 5 — subir HSTS, y solo entonces

Las plantillas salen con `Strict-Transport-Security "max-age=300"`. Es deliberado: **HSTS es la única
cabecera de esta lista que no se puede deshacer.** Si publicas `max-age=31536000` y el certificado
falla, los navegadores que ya vieron la cabecera se niegan a conectar durante un año.

Una vez verificado el paso 4 y la renovación en seco, subirla en `config/nginx/prod/peaker.conf.template`
—los dos bloques de 443— y recargar:

```
add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
```

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml restart ingress
```

### Paso 6 — probar la renovación **el primer día**

Es el fallo clásico: todo funciona, y a los 60 días el certificado no se renueva porque el puerto 80
se cerró «ya que todo va por HTTPS» o porque el volumen no era persistente. En seco cuesta un minuto:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
  run --rm --entrypoint certbot certbot renew --dry-run
```

**`--entrypoint certbot` no es opcional aquí.** En el overlay de producción el `entrypoint` del
servicio es el bucle de renovación cada 12 h; sin sustituirlo, los argumentos `renew --dry-run` se
pasarían al `sh -c` del bucle y no harían nada, dando un falso verde.

### Por qué `Jwt__RequireHttpsMetadata` sigue en `false`

Es la duda que reaparece cada vez que alguien revisa esta configuración. `Jwt__Authority` es
`http://auth-service:8080`, un nombre de la red interna de Compose. `Common.API/Security/JwtExtensions.cs`
construye el `ConfigurationManager` con `new HttpDocumentRetriever { RequireHttps = ... }`, que rechaza
una URL `http:` **antes de pedirla**. Subirlo a `true` dejaría al gateway, a `account-service`, a
`ascent-service` y a `social-service` sin poder descargar el JWKS: todas las peticiones autenticadas responderían 401 y el
check `jwks` de `/health/ready` quedaría en rojo.

Ese salto no sale de la red bridge de Compose ni cruza el host. El TLS que importa se termina en el
`ingress`. La alternativa —apuntar la autoridad a `https://api.<dominio>`— obligaría a los servicios a
salir a internet y volver por nginx solo para leer sus propias claves, con una dependencia de arranque
circular. No se hace.

## Rotar la clave de firma de los JWT

`auth-service` es el emisor único y custodio de la clave privada RS256; el resto de servicios
validan contra el JWKS que publica en `/.well-known/jwks.json`. El `kid` **no se configura**: se
deriva del SHA-256 de la clave pública, así que cambia solo cuando cambia la clave.

Rotar sin cortar el servicio exige publicar las dos claves a la vez durante una ventana de
solapamiento. `AuthToken__PreviousPrivateKeyPem` existe para eso: si está presente y su `kid` no
coincide con el de la actual, el JWKS publica **dos** entradas y `auth-service` acepta tokens
firmados con cualquiera de ellas.

1. Generar la clave nueva:

   ```bash
   openssl genrsa -out auth-signing-new.pem 2048
   ```

2. En `config/auth-service.env`, mover la clave que está en uso a `AuthToken__PreviousPrivateKeyPem`
   y poner la nueva en `AuthToken__PrivateKeyPem` (ambas en una línea, con `
` como salto).

3. Reiniciar solo `auth-service`. Desde ese momento firma con la nueva y sigue aceptando la antigua.

4. **Esperar** más que la suma de dos plazos antes de retirar la anterior:

   - `Jwt__MetadataAutomaticRefreshInterval` (5 min por defecto), que es lo que tardan los demás
     servicios en releer el JWKS;
   - `AuthToken__AccessTokenLifetime` (15 min), que es lo que viven los tokens ya emitidos.

   Veinte minutos cubren las dos con margen.

5. Vaciar `AuthToken__PreviousPrivateKeyPem` y reiniciar `auth-service` otra vez.

Comprobaciones: `curl -s http://127.0.0.1:8081/.well-known/jwks.json` debe devolver dos claves con
`kid` distinto durante el paso 3 y una sola tras el paso 5. Y `/health/ready` de `gateway`,
`account-service`, `ascent-service` y `social-service` incluye un check `jwks`: si el JWKS no se resuelve, el servicio
**no llega a estar listo** en lugar de devolver 401 en silencio.

Si `auth-service` no responde al caducar la caché, los validadores siguen aceptando tokens con la
última configuración buena conocida (`ValidateWithLKG`, hasta
`Jwt__MetadataLastKnownGoodLifetime`, 24 h por defecto): una caída de auth degrada el alta de sesión,
no tumba toda la autorización.

## Cambiar la audiencia de los JWT

Cada servicio que valida tokens declara **su** audiencia en `Jwt__Audiences__0`
—`peaker-gateway`, `peaker-account`, `peaker-ascent`, `peaker-social`— y `auth-service` emite el `aud`
como array con todas ellas en `AuthToken__Audiences__n`, más `AuthToken__SelfAudience` para la suya.
Así, un servicio nuevo no acepta los tokens ya emitidos hasta que se le añade su audiencia
explícitamente. `peak-service` no aparece: es catálogo público y no monta autenticación.

**Alta de un servicio nuevo** (lo que se hizo con `social-service`). No hay audiencia vieja que
retirar, así que basta con el orden: primero `auth-service` emitiendo la audiencia nueva, y solo
después, pasados al menos 15 minutos para que caduquen los access tokens anteriores, se expone la
ruta del servicio en el gateway. Si se abre antes, los tokens vivos sin la audiencia devuelven `401`
hasta su siguiente rotación.

Cambiar una audiencia rompe en los dos sentidos a la vez, así que **no se cambia de golpe**. El
patrón es el mismo que el de la rotación de clave, con una ventana de solapamiento:

1. Añadir la audiencia **nueva** al emisor, sin quitar la vieja, y reiniciar solo `auth-service`:

   ```
   AuthToken__Audiences__0=peaker-gateway
   ...
   AuthToken__Audiences__5=<audiencia nueva>
   ```

2. Añadir la audiencia nueva al validador que corresponda, junto a la que ya acepta, y reiniciarlo:

   ```
   Jwt__Audiences__0=<audiencia vieja>
   Jwt__Audiences__1=<audiencia nueva>
   ```

3. **Esperar** `AuthToken__AccessTokenLifetime` (15 min) a que caduquen los tokens ya emitidos.

4. Retirar la audiencia vieja de las dos partes y reiniciar. Si se retira antes de tiempo, todo
   token vivo emitido con la anterior pasa a devolver `401`.

Una audiencia mal escrita **ya no arranca en silencio**: `Jwt__Audiences` vacío detiene el servicio
al arrancar, y `AuthToken__SelfAudience` fuera de `AuthToken__Audiences` detiene `auth-service`, que
si no rechazaría los tokens que él mismo emite. Antes el síntoma era un `401` genérico,
indistinguible de un token inválido.

## Replay de perfiles hacia social-service

`social-service` guarda su propia copia de la visibilidad de cada perfil, alimentada por
`ProfileUpdated` (`DESIGN.md` §5.6 y §7bis.1). Los perfiles creados antes de desplegarlo nunca
emitieron ese evento al crearse, así que social-service no los conoce: seguirlos devolvería `404`.
Peor, un perfil que pasó a privado antes del despliegue no puede verse como público por error,
porque sin fila se trata como inexistente.

Se lanza **una vez**, con un token de administrador, después de desplegar account-service y
social-service y antes de abrir las rutas de seguir en el gateway:

```bash
curl -X POST -H "Authorization: Bearer <token de admin>" https://api.<dominio>/api/admin/profiles/replay
```

Responde `202` con `profilesRepublished`. Es idempotente para todos los consumidores: social-service
ignora un evento más antiguo que el que ya aplicó, y ascent-service solo desaloja su caché. Repetirlo
no hace daño, pero vuelca un evento por perfil en el outbox de account-service.

## Moderación de contenidos

El Reglamento de Servicios Digitales (DSA) obliga a tramitar los avisos de contenido ilícito, a
explicar cada retirada a quien publicó el contenido y a avisar a las autoridades ante un delito grave.
El código cubre lo primero y lo segundo; esta sección es **el procedimiento operativo**, que no
ejecuta ninguna máquina. Las condiciones de uso (sección 5) lo prometen al público, así que lo que diga
aquí es un compromiso, no una recomendación.

Todo se opera por la API con un token del rol `Admin` (`/api/admin/social/**`). No hay pantalla de
administración hasta P9.

### Qué llega y por dónde

- **Denuncias** de usuarios con sesión, desde el portal (`POST /api/social/reports`).
- **Avisos** de cualquiera, con o sin cuenta, desde `/legal/report` (`POST /api/social/notices`). El
  notificante recibe un acuse por correo en el momento, con la referencia, que es el id del aviso.

Los dos acaban en la misma cola. El plazo de **72 horas** empieza a contar al recibirlos.

### Revisar la cola

```bash
curl -H "Authorization: Bearer <token de admin>" \
  "https://api.<dominio>/api/admin/social/reports?status=Open&page=1&size=20"
```

`status` admite `Open`, `InReview` y `Resolved`. La lista va de la más antigua a la más reciente: la
primera es la que antes vence. Revísala **al menos una vez al día**; con dos días sin mirar ya no se
llega a las 72 horas.

1. **Asignarse** la denuncia antes de estudiarla, para que no la tramiten dos personas:
   `POST /api/admin/social/reports/{reportId}/assign` (pasa a `InReview`).
2. **Valorar** el contenido. Un aviso trae la URL y la explicación del notificante, pero no el objetivo:
   hay que abrir la URL y sacar de ella el id de la ascensión, de la foto (con su ascensión) o del
   perfil.
3. **Decidir**, una de dos:
   - **Ocultar**, si el contenido es ilícito o incumple las condiciones. Se retira **de inmediato**:

     ```bash
     curl -X POST -H "Authorization: Bearer <token de admin>" -H "Content-Type: application/json" \
       https://api.<dominio>/api/admin/social/moderation/hide \
       -d '{"targetType":"Ascent","targetId":"<id>","ascentId":null,"reason":"PersonalData",
            "statement":"<explicación concreta para el afectado>","reportId":"<id de la denuncia>"}'
     ```

     `targetType` es `Ascent`, `Photo` (con `ascentId`) o `Profile`; `reason`, uno de los nueve motivos
     del catálogo (`DESIGN.md` §7bis.6). **`statement` es lo que lee el afectado** en su bandeja como
     declaración de motivos (art. 17): concreta, sin copiar la denuncia y **sin nombrar nunca al
     denunciante**. Con `reportId`, la denuncia queda resuelta y, si era un aviso, el notificante recibe
     la decisión por correo.
   - **Descartar**, si no hay nada que retirar: `POST /api/admin/social/reports/{reportId}/dismiss`. Si
     era un aviso, el notificante recibe por correo que no se han tomado medidas.
4. **Restaurar** si se revisa una decisión —por ejemplo, tras la respuesta del afectado al correo de
   contacto—: el mismo cuerpo contra `…/moderation/restore`, con un `statement` que explique el porqué.
   El afectado recibe otra declaración en su bandeja.

Ocultar sin denuncia previa (revisión propia) es igual, sin `reportId`. La traza de cada decisión
queda en `moderation_actions`, que no admite cambios ni borrados, y se consulta con
`GET /api/admin/social/moderation/actions`.

### Casos graves o reiterados

Si el mismo usuario reincide o el contenido es grave, además de ocultar se puede **bloquear la cuenta**
en auth-service: `POST /api/admin/users/{userId}/lock` (y `…/unlock` para revertirlo). Al afectado se
le explica en una declaración de motivos, ocultando su perfil con un `statement` que lo diga.

### Artículo 18: sospecha de delito que amenaza la vida o la seguridad

Si un contenido, una denuncia o un aviso hace sospechar de un delito que amenaza la vida o la seguridad
de alguien —amenazas creíbles de muerte o de agresión, indicios de abuso de menores, una persona en
peligro inminente—, el procedimiento **no espera a las 72 horas**:

1. **Avisa de inmediato a las autoridades.** En España, **112** si hay peligro inminente; en otro
   caso, la Policía Nacional o la Guardia Civil (denuncia en comisaría o en su sede electrónica). Si la
   amenaza afecta a otro Estado miembro, a sus autoridades policiales, o a Europol si no se sabe cuál
   es. Comunica toda la información disponible: qué se ha visto, dónde, cuándo y el identificador del
   usuario.
2. **Conserva las pruebas antes de tocar nada**: la URL, capturas con fecha y hora, el id del
   contenido y del usuario, y la denuncia o el aviso de origen. Ocultar no borra el contenido, pero
   apúntalo igualmente fuera del sistema.
3. **Oculta el contenido** con `reason` `Violence` o `IllegalContent` y un `statement` neutro. No
   menciones al afectado que se ha avisado a las autoridades: podría frustrar la investigación.
4. **Deja constancia** fuera del repositorio de cuándo se avisó, a quién, por qué vía y con qué
   referencia, para poder acreditarlo.

Los datos personales que se entregan en ese aviso tienen base jurídica en la obligación legal del
propio art. 18 (art. 6.1.c del RGPD).

### Correo y plazos de conservación

Los acuses y las decisiones salen de social-service con la configuración `Moderation__Mail__*`
(`deploy/DEPLOYMENT.md` §5.2). Si un correo no sale, el mensaje se aparca en el outbox de
social-service (sección siguiente): el notificante no se entera, así que hay que vigilar `Degraded`.

El nombre y el correo del notificante se anonimizan solos seis meses después de resolver el aviso
(`DataRetention__NotifierData`). La traza y las declaraciones de motivos se conservan dos años; su
purga todavía no existe porque ninguna acción tiene esa edad.

## Outbox: mensajes aparcados y cómo desaparcarlos

Todo lo crítico viaja en el outbox —correos, eventos de integración y la confirmación de los activos
de Cloudinary—, así que un mensaje que no sale es una pérdida silenciosa. El procesador reintenta con
backoff exponencial acotado (`Outbox__RetryBackoffBase` → `Outbox__RetryBackoffCap`) y, al agotar
`Outbox__MaxAttempts`, **aparca** el mensaje: deja de seleccionarlo y sigue con los de detrás. Antes
lo reintentaba para siempre, y como el lote se ordena por antigüedad, un mensaje envenenado frenaba a
todos los que venían después.

El tope de 12 intentos no es arbitrario: un envío de correo aplazado por la cuota global de 150/hora
(`DESIGN.md` §4.6) es un fallo **legítimo** que se recupera solo, y con esos plazos la ventana
cubierta pasa de dos horas.

Un mensaje aparcado se ve sin entrar en la base de datos: `/health/ready` pasa a **`Degraded`**
—respondiendo 200, sin sacar el contenedor de servicio— y el log lleva el `LogWarning` con el
recuento. La misma señal se publica como métrica (`ARCHITECTURE.md` §10).

```bash
docker compose exec db-auth-service \
  mysql -u <usuario> -p peaker_auth -e \
  "SELECT id, type, attempt_count, error FROM outbox_messages WHERE processed_at_utc IS NULL AND attempt_count >= 12;"
```

Desaparcar es **manual y deliberado**: primero se corrige la causa —un consumidor, una credencial,
un contrato—, y solo después se reintenta. Un mensaje que vuelve a la cola sin arreglar nada se
limita a gastar otros doce intentos.

```sql
UPDATE outbox_messages SET attempt_count = 0, next_attempt_at_utc = NULL WHERE id = '<id>';
```

## Trabajar con `dotnet ef` desde el host

`env_file:` solo inyecta variables dentro de un contenedor, así que `dotnet ef` no las recibe.
Además los `.env` apuntan a hostnames de Compose (`db-auth-service`) que no resuelven fuera de su
red. `scripts/Use-DevDatabase.ps1` hace el puente: lee el usuario y la contraseña del `.env` y
exporta `ConnectionStrings__<Servicio>Database` apuntando a `localhost` y al puerto publicado.

```powershell
. .\scripts\Use-DevDatabase.ps1 auth          # auth | account | peak | ascent | social
```

```bash
source ./scripts/use-dev-database.sh auth
```

Hace falta para `database update`, `migrations remove` y `migrations list`. Para
`migrations add` y `migrations script` no: no abren conexión. Detalle en
`.claude/docs/DEVELOPMENT.md` §8.
