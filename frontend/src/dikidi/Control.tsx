import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { Link } from "react-router";
import type { Role } from "../auth";
import { ControlError, getControl, requestSync, uploadExcel } from "./api";
import type {
  Connection,
  ControlState,
  DataState,
  ExcelResult,
  Job,
  Period,
  SyncMode,
} from "./api";

const dayTime = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "short",
  timeStyle: "short",
  timeZone: "Europe/Moscow",
});

const modeTitles: Record<SyncMode, string> = {
  morning: "график и предыдущий день",
  evening: "записи за сегодня",
};

const stateTitles: Record<string, string> = {
  absent: "пока нет данных",
  partial: "неполные данные",
  empty: "пустой снимок",
  complete: "полный снимок",
};

const jobTitles: Record<string, string> = {
  queued: "в очереди",
  running: "выполняется",
  success: "обновлено",
  empty: "пустой снимок",
  partial: "неполные данные",
  error: "ошибка",
  auth_required: "нужен повторный вход",
};

const errorTitles: Record<string, string> = {
  auth_required: "нужен повторный вход в DIKIDI",
  timeout: "истекло время ожидания DIKIDI",
  profile_busy: "профиль браузера занят",
  page_unavailable: "страница DIKIDI недоступна",
  access_denied: "в DIKIDI недостаточно прав",
  layout_changed: "разметка DIKIDI изменилась",
  browser_unavailable: "локальный браузер недоступен",
  invalid_profile: "профиль браузера не настроен",
  lease_expired: "воркер не завершил задачу вовремя",
  incomplete_sections: "получены не все запрошенные разделы",
};

function showTime(value: string) {
  return dayTime.format(new Date(value));
}

function showDay(value: string) {
  return value.split("-").reverse().join(".");
}

function DataLine({ name, data }: { name: string; data: DataState }) {
  return (
    <>
      <dt>{name}</dt>
      <dd>
        {stateTitles[data.state]}
        {data.last_complete_at && (data.fresh ? ", актуален" : ", требует обновления")}
        {data.state === "partial" && `, дней проверено: ${data.covered_days} из ${data.requested_days}`}
        {data.last_complete_at && <span className="control-detail">
          последний полный снимок {showTime(data.last_complete_at)}
        </span>}
        {data.observed_at && data.observed_at !== data.last_complete_at && (
          <span className="control-detail">последняя проверка {showTime(data.observed_at)}</span>
        )}
      </dd>
    </>
  );
}

function JobHistory({ jobs }: { jobs: Job[] }) {
  if (jobs.length === 0) return <p>заданий ещё не было</p>;

  return (
    <details>
      <summary>история синхронизаций</summary>
      <ol className="control-history">
        {jobs.map((job) => (
          <li key={job.id}>
            <strong>{jobTitles[job.status] ?? "неизвестный статус"}</strong>
            <span className="control-detail">
              {modeTitles[job.mode]}, {showDay(job.start_date)} – {showDay(job.end_date)}
            </span>
            <span className="control-detail">
              {showTime(job.finished_at ?? job.created_at)}, попыток: {job.attempts}
            </span>
            {job.events.filter((event) => event.error_code).map((event) => (
              <span className="control-detail" key={`${event.at}/${event.attempt}`}>
                {showTime(event.at)} · {errorTitles[event.error_code ?? ""] ?? "ошибка синхронизации"}
              </span>
            ))}
          </li>
        ))}
      </ol>
    </details>
  );
}

function excelMessage(result: ExcelResult): string {
  const title = {
    success: "файл импортирован",
    empty: "в файле нет записей за выбранный период",
    partial: "файл обработан частично",
    error: "импорт не завершён",
  }[result.status];
  const held = result.counts.held;
  return held ? `${title}. строк на сверку: ${held}` : title;
}

function requestError(error: unknown, fallback: string): string {
  if (!(error instanceof ControlError)) return fallback;
  if (error.status === 403 || error.status === 404) return "подключение недоступно";
  if (error.code === "period_busy") return "дождитесь выполнения задачи за другой период";
  if (error.code === "connection_disabled") return "подключение отключено";
  if (error.status === 413) return "максимальный размер файла 8 МБ";
  if (error.status === 422) return fallback;
  return "не удалось получить ответ. обновите состояние перед повторной попыткой";
}

function ConnectionPanel({
  connection,
  period,
  reload,
  onExpired,
}: {
  connection: Connection;
  period: Period;
  reload: () => void;
  onExpired: () => void;
}) {
  const [mode, setMode] = useState<SyncMode>("morning");
  const [pending, setPending] = useState<"sync" | "excel" | null>(null);
  const [message, setMessage] = useState("");
  const [failure, setFailure] = useState("");

  async function submit(action: "sync" | "excel", execute: () => Promise<string>) {
    if (pending) return;
    setMessage("");
    setFailure("");
    setPending(action);
    try {
      setMessage(await execute());
      reload();
    } catch (error) {
      if (error instanceof ControlError && error.status === 401) {
        onExpired();
      } else {
        setFailure(requestError(error, action === "excel"
          ? "проверьте выгрузку Excel и период"
          : "не удалось запросить синхронизацию"));
      }
    } finally {
      setPending(null);
    }
  }

  async function sendExcel(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const form = event.currentTarget;
    const values = new FormData(form);
    const file = values.get("file");
    const format = file instanceof File ? file.name.toLowerCase().split(".").pop() : null;
    if (!(file instanceof File) || !file.size || (format !== "xls" && format !== "xlsx")) {
      setMessage("");
      setFailure("выберите непустую выгрузку XLS или XLSX");
      return;
    }
    if (file.size > 8 * 1024 * 1024) {
      setMessage("");
      setFailure("максимальный размер файла 8 МБ");
      return;
    }

    await submit("excel", async () => {
      const result = await uploadExcel(connection.id, file, format, {
        start_date: String(values.get("start_date")),
        end_date: String(values.get("end_date")),
      });
      if (result.status !== "error") form.reset();
      return excelMessage(result);
    });
  }

  const titleId = `connection-${connection.id}`;
  return (
    <article className="control-branch" aria-labelledby={titleId}>
      <h2 id={titleId}>{connection.branch_name}</h2>
      <p>{connection.enabled ? "подключение активно" : "подключение отключено"}</p>
      {connection.authorization_required && (
        <p role="status">
          нужен повторный вход в DIKIDI. войдите вручную в настроенном профиле воркера и запросите обновление.
        </p>
      )}
      <dl className="control-data">
        <dt>последняя успешная синхронизация</dt>
        <dd>{connection.last_success_at ? showTime(connection.last_success_at) : "ещё не было"}</dd>
        <dt>время запуска, МСК</dt>
        <dd>утро {connection.morning_time}, вечер {connection.evening_time ?? "не задан"}</dd>
        <DataLine name="график" data={connection.schedule} />
        <DataLine name="записи" data={connection.visits} />
      </dl>
      <JobHistory jobs={connection.jobs} />
      <form className="control-form" onSubmit={(event) => {
        event.preventDefault();
        void submit("sync", async () => {
          const result = await requestSync(connection.id, mode);
          if (result.state === "coalesced") return "задача уже есть в очереди";
          return result.state === "fresh" ? "данные актуальны" : "задача поставлена в очередь";
        });
      }}>
        <label>
          режим обновления
          <select value={mode} onChange={(event) => setMode(event.target.value as SyncMode)}>
            <option value="morning">{modeTitles.morning}</option>
            <option value="evening">{modeTitles.evening}</option>
          </select>
        </label>
        <button type="submit" disabled={!connection.enabled || pending !== null}>
          {pending === "sync" ? "отправляем…" : "запросить обновление"}
        </button>
      </form>
      <form className="control-form" onSubmit={sendExcel}>
        <h3>резервный импорт Excel</h3>
        <label>
          начало периода
          <input type="date" name="start_date" defaultValue={period.start_date} required />
        </label>
        <label>
          конец периода
          <input type="date" name="end_date" defaultValue={period.end_date} required />
        </label>
        <label>
          выгрузка XLS или XLSX
          <input type="file" name="file" accept=".xls,.xlsx" required />
        </label>
        <button type="submit" disabled={!connection.enabled || pending !== null}>
          {pending === "excel" ? "проверяем файл…" : "загрузить и проверить"}
        </button>
      </form>
      {message && <p role="status">{message}</p>}
      {failure && <p className="error" role="alert">{failure}</p>}
    </article>
  );
}

export default function Control({ role, onExpired }: { role: Role; onExpired: () => void }) {
  const [data, setData] = useState<ControlState | null>(null);
  const [defaultPeriod, setDefaultPeriod] = useState<Period | null>(null);
  const [selectedDay, setSelectedDay] = useState<string>();
  const [attempt, setAttempt] = useState(0);
  const [pending, setPending] = useState(true);
  const [error, setError] = useState("");

  function reload() {
    setPending(true);
    setError("");
    setAttempt((value) => value + 1);
  }

  function selectDay(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const day = new FormData(event.currentTarget).get("day");
    if (typeof day !== "string" || !day) return;
    setSelectedDay(day);
    reload();
  }

  useEffect(() => {
    const controller = new AbortController();
    getControl(controller.signal, selectedDay)
      .then((result) => {
        if (controller.signal.aborted) return;
        setData(result);
        if (!selectedDay) setDefaultPeriod(result.period);
      })
      .catch((failure) => {
        if (controller.signal.aborted) return;
        if (failure instanceof ControlError && failure.status === 401) {
          onExpired();
        } else {
          setData(null);
          setError(requestError(failure, "не удалось проверить состояние DIKIDI"));
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setPending(false);
      });
    return () => controller.abort();
  }, [attempt, onExpired, selectedDay]);

  return (
    <section aria-labelledby="control-title">
      <Link to={`/${role}`}>назад в кабинет</Link>
      <h1 className="control-title" id="control-title">интеграция DIKIDI</h1>
      <button type="button" disabled={pending} onClick={reload}>обновить состояние</button>
      {defaultPeriod && (
        <form className="control-form" onSubmit={selectDay}>
          <label>
            дата состояния
            <input type="date" name="day" defaultValue={defaultPeriod.start_date} required />
          </label>
          <button type="submit" disabled={pending}>показать</button>
        </form>
      )}
      {pending && <p role="status">проверяем состояние…</p>}
      {error && <p className="error" role="alert">{error}</p>}
      {data && (
        <>
          <p role="status">состояние на {showDay(data.period.start_date)}, МСК</p>
          {data.connections.length === 0 && <p>нет подключённых филиалов</p>}
          {data.connections.map((connection) => (
            <ConnectionPanel
              key={connection.id}
              connection={connection}
              period={defaultPeriod ?? data.period}
              reload={reload}
              onExpired={onExpired}
            />
          ))}
        </>
      )}
    </section>
  );
}
