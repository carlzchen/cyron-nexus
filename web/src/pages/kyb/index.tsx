import { useEffect, useMemo, useState } from "react";
import type { FormEvent, HTMLAttributes, Key } from "react";
import {
  Alert,
  Button,
  Card,
  Empty,
  Input,
  Radio,
  Space,
  Spin,
  Table,
  Tag,
  Typography,
} from "antd";
import type { TableProps } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import dayjs from "dayjs";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { useMe } from "@/api/hooks";
import { ProblemAlert } from "@/components";
import { useI18n } from "@/i18n";
import {
  compareRatioDesc,
  controlTypeColor,
  controlTypeLabel,
  controlTypeRank,
  formatRatioPercent,
  formatUboPath,
  isUsccFormatValid,
  isZeroRatio,
  missingLayers,
  normalizeUscc,
  pathStepLabel,
  providerLabel,
} from "./format";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function problemCode(error: unknown): string | null {
  if (typeof error !== "object" || error === null) return null;
  const code = (error as { code?: unknown }).code;
  return typeof code === "string" ? code : null;
}

function problemStringField(error: unknown, field: string): string | null {
  if (typeof error !== "object" || error === null) return null;
  const value = (error as Record<string, unknown>)[field];
  return typeof value === "string" ? value : null;
}

/**
 * KYB page (US-18): create a KYB project, then show the beneficial-owner list.
 * Without a project id the page shows the creation form; `/kyb/:id` shows the
 * penetration result. Route wiring is planner-owned.
 */
export default function KybPage() {
  const {
    id,
    project_id: projectIdParam,
    projectId: camelProjectId,
  } = useParams<{ id?: string; project_id?: string; projectId?: string }>();
  const projectId = id ?? projectIdParam ?? camelProjectId ?? "";
  const createMode = projectId === "" || projectId === "new";

  return (
    <div data-testid="page-kyb" style={{ maxWidth: 1200, margin: "0 auto" }}>
      {createMode ? <KybCreateForm /> : <UboView projectId={projectId} />}
    </div>
  );
}

function KybCreateForm() {
  const { t } = useI18n();
  const navigate = useNavigate();
  const me = useMe();
  const [uscc, setUscc] = useState("");
  const [groupId, setGroupId] = useState<string | undefined>(undefined);
  const [companyName, setCompanyName] = useState("");
  const [title, setTitle] = useState("");
  const [usccError, setUsccError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);

  const create = useMutation({
    mutationFn: async (body: Schemas["KybProjectCreate"]): Promise<Schemas["Project"]> =>
      unwrap(await api.POST("/kyb/projects", { body })),
    onSuccess: (project) => navigate(`/kyb/${project.id}`),
  });

  const groups = me.data?.groups ?? [];
  const isProjectExists = problemCode(create.error) === "PROJECT_EXISTS";
  const existingProjectId = problemStringField(create.error, "existing_project_id");

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    create.reset();

    const normalized = normalizeUscc(uscc);
    if (!isUsccFormatValid(normalized)) {
      setUsccError(t("kyb.uscc_invalid"));
      return;
    }
    setUsccError(null);

    if (groupId === undefined) {
      setFormError(t("kyb.group_required"));
      return;
    }
    setFormError(null);

    const body: Schemas["KybProjectCreate"] = { uscc: normalized, group_id: groupId };
    const trimmedCompany = companyName.trim();
    const trimmedTitle = title.trim();
    if (trimmedCompany !== "") body.company_name = trimmedCompany;
    if (trimmedTitle !== "") body.title = trimmedTitle;
    create.mutate(body);
  };

  return (
    <Space direction="vertical" size="large" style={{ width: "100%" }}>
      <div>
        <Typography.Title level={3} style={{ marginBottom: 4 }}>
          {t("kyb.create_title")}
        </Typography.Title>
        <Typography.Text type="secondary">
          {t("kyb.create_subtitle")}
        </Typography.Text>
      </div>

      <Card data-testid="kyb-create-card">
        <form onSubmit={submit}>
          <Space direction="vertical" size="middle" style={{ width: "100%" }}>
            {isProjectExists ? (
              <Alert
                data-testid="kyb-project-exists"
                type="warning"
                showIcon
                message={t("kyb.exists_title")}
                description={
                  existingProjectId ? (
                    <Link to={`/kyb/${existingProjectId}`} data-testid="kyb-existing-link">
                      {t("kyb.open_existing")}
                    </Link>
                  ) : (
                    t("kyb.exists_hint")
                  )
                }
              />
            ) : null}
            <ProblemAlert error={isProjectExists ? undefined : create.error} />

            <div>
              <Typography.Text strong>{t("kyb.uscc_label")}</Typography.Text>
              <Input
                data-testid="kyb-uscc"
                style={{ marginTop: 8 }}
                value={uscc}
                maxLength={18}
                autoComplete="off"
                placeholder={t("kyb.uscc_placeholder")}
                onChange={(event) => {
                  setUscc(event.target.value);
                  setUsccError(null);
                  create.reset();
                }}
              />
              {usccError !== null ? (
                <Alert
                  data-testid="kyb-uscc-error"
                  type="error"
                  showIcon
                  message={usccError}
                  style={{ marginTop: 8 }}
                />
              ) : null}
            </div>

            <div>
              <Typography.Text strong>{t("kyb.group_label")}</Typography.Text>
              <div style={{ marginTop: 8 }}>
                {me.isPending ? (
                  <Typography.Text type="secondary">{t("kyb.groups_loading")}</Typography.Text>
                ) : groups.length === 0 ? (
                  <Typography.Text type="secondary">{t("kyb.no_groups")}</Typography.Text>
                ) : (
                  <Radio.Group value={groupId} onChange={(event) => setGroupId(event.target.value as string)}>
                    <Space wrap>
                      {groups.map((group) => (
                        <Radio.Button key={group.id} value={group.id} data-testid={`kyb-group-${group.code}`}>
                          {group.name}
                        </Radio.Button>
                      ))}
                    </Space>
                  </Radio.Group>
                )}
              </div>
              {me.isError ? <ProblemAlert error={me.error} /> : null}
            </div>

            <div>
              <Typography.Text strong>{t("kyb.company_label")}</Typography.Text>
              <Input
                data-testid="kyb-company-name"
                style={{ marginTop: 8 }}
                value={companyName}
                maxLength={300}
                placeholder={t("kyb.company_placeholder")}
                onChange={(event) => setCompanyName(event.target.value)}
              />
            </div>

            <div>
              <Typography.Text strong>{t("kyb.title_label")}</Typography.Text>
              <Input
                data-testid="kyb-title"
                style={{ marginTop: 8 }}
                value={title}
                maxLength={200}
                placeholder={t("kyb.title_placeholder")}
                onChange={(event) => setTitle(event.target.value)}
              />
            </div>

            {formError !== null ? (
              <Alert data-testid="kyb-form-error" type="error" showIcon message={formError} />
            ) : null}

            <Button
              type="primary"
              htmlType="submit"
              data-testid="kyb-create-submit"
              loading={create.isPending}
            >
              {t("kyb.create_submit")}
            </Button>
          </Space>
        </form>
      </Card>
    </Space>
  );
}

function UboView({ projectId }: { projectId: string }) {
  const { t } = useI18n();
  const validProject = UUID_RE.test(projectId);
  const [expandedKeys, setExpandedKeys] = useState<readonly Key[]>([]);
  const [latest, setLatest] = useState<Schemas["UboComputation"] | null>(null);
  const queryClient = useQueryClient();
  const projectQuery = useQuery({
    queryKey: ["kyb-project", projectId],
    queryFn: async (): Promise<Schemas["ProjectDetail"]> =>
      unwrap(await api.GET("/projects/{project_id}", { params: { path: { project_id: projectId } } })),
    enabled: validProject,
    refetchInterval: (query) => {
      const project = query.state.data;
      if (!project) return false;
      const active = ["ingesting", "parsing", "extracting", "enriching", "graphing", "ruling"];
      return active.includes(project.status) || (project.status === "created" && !project.status_reason && project.current_run_no > 0)
        ? 2500 : false;
    },
  });
  const project = projectQuery.data;
  const processing = project !== undefined && (
    ["ingesting", "parsing", "extracting", "enriching", "graphing", "ruling"].includes(project.status) ||
    (project.status === "created" && !project.status_reason && project.current_run_no > 0)
  );
  const canRetry = project !== undefined &&
    (["partial", "failed"].includes(project.status) || (project.status === "created" && (!!project.status_reason || project.current_run_no === 0)));
  const startRun = useMutation({
    mutationFn: async () => unwrap(await api.POST("/projects/{project_id}/runs", {
      params: { path: { project_id: projectId } },
    })),
    onSuccess: async () => {
      setLatest(null);
      await queryClient.invalidateQueries({ queryKey: ["kyb-project", projectId] });
    },
  });

  const pageQuery = useQuery({
    queryKey: ["kyb-ubo", projectId],
    queryFn: async (): Promise<Schemas["UboResultPage"]> =>
      unwrap(
        await api.GET("/kyb/projects/{project_id}/ubo", {
          params: { path: { project_id: projectId } },
        }),
      ),
    enabled: validProject,
    refetchInterval: processing ? 2500 : false,
  });

  const refetchUbo = pageQuery.refetch;
  useEffect(() => {
    if (processing) setLatest(null);
    if (projectQuery.isSuccess) void refetchUbo();
  }, [processing, project?.current_run_no, projectQuery.isSuccess, refetchUbo]);

  const recompute = useMutation({
    mutationFn: async (): Promise<Schemas["UboComputation"]> =>
      unwrap(
        await api.POST("/kyb/projects/{project_id}/ubo", {
          params: { path: { project_id: projectId } },
        }),
      ),
    onSuccess: (computation) => setLatest(computation),
  });

  const items = useMemo(
    () => latest?.owners ?? pageQuery.data?.items ?? [],
    [latest, pageQuery.data],
  );
  const incomplete = latest?.incomplete ?? pageQuery.data?.incomplete ?? false;
  const cyclesTruncated = latest?.cycles_truncated ?? pageQuery.data?.cycles_truncated ?? false;
  const layers = useMemo(() => missingLayers(items), [items]);
  const identified = useMemo(
    () =>
      items
        .filter((item) => !isZeroRatio(item.ratio))
        .sort(
          (left, right) =>
            compareRatioDesc(left.ratio, right.ratio) ||
            controlTypeRank(left.control_type) - controlTypeRank(right.control_type) ||
            left.person_name.localeCompare(right.person_name, "zh-Hans-CN"),
        ),
    [items],
  );
  const unidentified = useMemo(() => items.filter((item) => isZeroRatio(item.ratio)), [items]);

  const computedAt = latest
    ? t("kyb.just_now")
    : pageQuery.data?.computed_at
      ? dayjs(pageQuery.data.computed_at).format("YYYY-MM-DD HH:mm:ss")
      : "—";

  const columns: TableProps<Schemas["UboResult"]>["columns"] = [
    {
      title: t("kyb.col.name"),
      dataIndex: "person_name",
      render: (_value, record) => (
        <Space direction="vertical" size={2}>
          <span>
            {record.person_entity_id ? (
              <Link
                to={`/projects/${projectId}/graph?entity=${record.person_entity_id}`}
                data-testid={`kyb-person-link-${record.id}`}
              >
                {record.person_name}
              </Link>
            ) : (
              <Typography.Text strong>{record.person_name}</Typography.Text>
            )}
          </span>
          {record.person_entity_id ? null : (
            <Typography.Text type="secondary" data-testid={`kyb-pending-id-${record.id}`}>
              {t("kyb.pending_id")}
            </Typography.Text>
          )}
          {record.missing_note ? (
            <Typography.Text type="secondary">{record.missing_note}</Typography.Text>
          ) : null}
        </Space>
      ),
    },
    {
      title: t("kyb.col.ratio"),
      dataIndex: "ratio",
      align: "right",
      render: (value: string, record) => (
        <span data-testid={`kyb-ratio-${record.id}`}>{formatRatioPercent(value) ?? "—"}%</span>
      ),
    },
    {
      title: t("kyb.col.control"),
      dataIndex: "control_type",
      render: (value: Schemas["UboControlType"], record) => (
        <Tag color={controlTypeColor(value)} data-testid={`kyb-control-${record.id}`}>
          {controlTypeLabel(value, t)}
        </Tag>
      ),
    },
    {
      title: t("kyb.col.status"),
      key: "status",
      render: (_value, record) =>
        record.incomplete ? (
          <Tag color="warning">{t("kyb.path_incomplete")}</Tag>
        ) : (
          <Tag color="success">{t("kyb.path_complete")}</Tag>
        ),
    },
  ];

  return (
    <Space direction="vertical" size="large" style={{ width: "100%" }}>
      <Space style={{ width: "100%", justifyContent: "space-between" }} wrap>
        <div>
          <Typography.Title level={3} style={{ marginBottom: 4 }}>
            {t("kyb.title")}
          </Typography.Title>
          <Typography.Text type="secondary">
            {t("kyb.subtitle")}
          </Typography.Text>
        </div>
        <Space>
          <Link to="/kyb" data-testid="kyb-new-project-link">
            {t("kyb.new_project")}
          </Link>
          <Button data-testid="kyb-recompute" loading={recompute.isPending} disabled={!project || processing || canRetry || !!project.status_reason?.includes("私有资料已更新")} onClick={() => recompute.mutate()}>
            {t("kyb.recompute")}
          </Button>
        </Space>
      </Space>

      {!validProject ? (
        <Alert data-testid="kyb-invalid-project" type="warning" showIcon message={t("kyb.invalid_project")} />
      ) : null}

      {projectQuery.isError ? <ProblemAlert error={projectQuery.error} /> : null}
      {project?.status_reason?.includes("私有资料已更新") ? (
        <Alert data-testid="kyb-private-pending" type="warning" showIcon
          message={t("kyb.private_pending_title")}
          description={t("kyb.private_pending_desc")} />
      ) : null}
      {processing ? (
        <Alert data-testid="kyb-processing" type="info" showIcon
          message={t("kyb.processing_title")} description={t("kyb.processing_desc")} />
      ) : null}
      {canRetry ? (
        <Alert data-testid="kyb-retry" type="warning" showIcon message={t("kyb.retry_title")}
          description={project?.status_reason || t("kyb.retry_desc")}
          action={<Button loading={startRun.isPending} onClick={() => startRun.mutate()}>{t("kyb.restart")}</Button>} />
      ) : null}
      {startRun.isError ? <ProblemAlert error={startRun.error} /> : null}

      {validProject && pageQuery.isPending ? (
        <div data-testid="kyb-loading">
          <Spin /> <Typography.Text type="secondary">{t("kyb.loading")}</Typography.Text>
        </div>
      ) : null}

      {validProject && pageQuery.isError && latest === null ? <ProblemAlert error={pageQuery.error} /> : null}

      {recompute.isError ? (
        ["PIPELINE_RUNNING", "RULES_RERUNNING"].includes(problemCode(recompute.error) ?? "") ? (
          <Alert
            data-testid="kyb-recompute-running"
            type="warning"
            showIcon
            message={t("kyb.recompute_running")}
          />
        ) : (
          <ProblemAlert error={recompute.error} />
        )
      ) : null}

      {validProject && projectQuery.isSuccess && !processing && !canRetry && pageQuery.isSuccess ? (
        <>
          {incomplete ? (
            <Alert
              data-testid="kyb-incomplete"
              type="warning"
              showIcon
              message={t("kyb.incomplete_title")}
              description={
                layers.length > 0 ? (
                  <div data-testid="kyb-missing-layers">
                    {t("kyb.missing_layers", { layers: layers.join(t("kyb.missing_layers_separator")) })}
                  </div>
                ) : (
                  <div data-testid="kyb-missing-layers">
                    {t("kyb.missing_layers_fallback")}
                  </div>
                )
              }
            />
          ) : null}

          {cyclesTruncated ? (
            <Alert
              data-testid="kyb-cycles"
              type="warning"
              showIcon
              message={t("kyb.cycles")}
            />
          ) : null}

          <Card data-testid="kyb-result-card">
            <Space direction="vertical" size="middle" style={{ width: "100%" }}>
              <Space wrap size="large">
                <Typography.Text strong data-testid="kyb-identified-count">
                  {t("kyb.identified_count", { count: identified.length })}
                </Typography.Text>
                {unidentified.length > 0 ? (
                  <Typography.Text type="secondary" data-testid="kyb-unrecognized">
                    {t("kyb.unrecognized", { count: unidentified.length })}
                  </Typography.Text>
                ) : null}
                <Typography.Text type="secondary" data-testid="kyb-computed-at">
                  {t("kyb.computed_at", { time: computedAt })}
                </Typography.Text>
              </Space>

              {identified.length === 0 ? (
                <Empty data-testid="kyb-empty" description={t("kyb.empty")} />
              ) : (
                <Table<Schemas["UboResult"]>
                  rowKey="id"
                  size="small"
                  pagination={false}
                  dataSource={identified}
                  columns={columns}
                  data-testid="kyb-owner-table"
                  onRow={(record) =>
                    ({ "data-testid": `kyb-row-${record.id}` }) as HTMLAttributes<HTMLElement>
                  }
                  expandable={{
                    expandedRowKeys: expandedKeys,
                    onExpandedRowsChange: (keys) => setExpandedKeys(keys),
                    expandedRowRender: (record) => <PathPanel record={record} />,
                    expandIcon: ({ expanded, onExpand, record }) => (
                      <Button
                        type="link"
                        size="small"
                        data-testid={`kyb-expand-${record.id}`}
                        onClick={(event) => onExpand(record, event)}
                      >
                        {expanded ? t("kyb.collapse_path") : t("kyb.expand_path")}
                      </Button>
                    ),
                  }}
                />
              )}
            </Space>
          </Card>
        </>
      ) : null}
    </Space>
  );
}

function PathPanel({ record }: { record: Schemas["UboResult"] }) {
  const { t } = useI18n();
  return (
    <div data-testid={`kyb-path-${record.id}`} style={{ padding: "4px 8px" }}>
      {record.path.length === 0 ? (
        <Typography.Text data-testid={`kyb-path-direct-${record.id}`}>{t("kyb.direct_holding")}</Typography.Text>
      ) : (
        <Space direction="vertical" size={6} style={{ width: "100%" }}>
          <Typography.Text data-testid={`kyb-path-chain-${record.id}`}>
            {formatUboPath(record.path, t)}
          </Typography.Text>
          <ol style={{ margin: 0, paddingLeft: 20 }}>
            {record.path.map((step, index) => (
              <li key={`${record.id}-step-${index}`} data-testid={`kyb-path-step-${record.id}-${index}`}>
                {step.src_ref.name} —{pathStepLabel(step, t)}→ {step.dst_ref.name}
                <Typography.Text type="secondary">
                  {" "}
                  {t("kyb.path_source", { provider: providerLabel(step.provider, t) })}
                </Typography.Text>
              </li>
            ))}
          </ol>
        </Space>
      )}
    </div>
  );
}
