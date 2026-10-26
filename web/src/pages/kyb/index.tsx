/**
 * Page: kyb — create a KYB project and show its beneficial owners (plan.md T46).
 *
 * Routes are planner-owned; this component can be mounted under `/kyb` (create
 * and view inline) or `/projects/:id/kyb` (view an existing project).
 */
import { useState, type HTMLAttributes } from "react";
import {
  Alert,
  Button,
  Card,
  Empty,
  Input,
  Radio,
  Space,
  Table,
  Tag,
  Typography,
} from "antd";
import type { TableProps } from "antd";
import { useMutation, useQuery } from "@tanstack/react-query";
import dayjs from "dayjs";
import { Link, useParams } from "react-router-dom";
import { api, unwrap, type Schemas } from "@/api/client";
import { useMe } from "@/api/hooks";
import { ProblemAlert } from "@/components";
import {
  USCC_PATTERN,
  controlTypeLabel,
  formatRatio,
  missingLayers,
  relTypeLabel,
  splitOwners,
} from "./ubo";

const USCC_HINT = "统一社会信用代码格式不正确：应为 18 位数字或大写字母（不含 I、O、S、V、Z）";

function problemOf(error: unknown): { code?: string; existingProjectId?: string } {
  if (typeof error !== "object" || error === null) return {};
  const value = error as { code?: unknown; existing_project_id?: unknown };
  return {
    code: typeof value.code === "string" ? value.code : undefined,
    existingProjectId:
      typeof value.existing_project_id === "string" ? value.existing_project_id : undefined,
  };
}

function PathDetail({ owner }: { owner: Schemas["UboResult"] }) {
  if (owner.path.length === 0) {
    // Edge case: no intermediate hops means the person holds the company directly.
    return (
      <Typography.Text type="secondary" data-testid="path-direct">
        直接持股
      </Typography.Text>
    );
  }

  return (
    <ol data-testid="ubo-path" style={{ margin: 0, paddingLeft: 20 }}>
      {owner.path.map((step) => {
        const ratio = (step.props as { ratio?: unknown }).ratio;
        return (
          <li key={step.edge_key} data-testid="ubo-path-step">
            <Typography.Text>{step.src_ref.name}</Typography.Text>
            <span> → </span>
            <Typography.Text>{step.dst_ref.name}</Typography.Text>
            <Tag style={{ marginLeft: 8 }}>{relTypeLabel(step.rel_type)}</Tag>
            {typeof ratio === "string" ? (
              <Typography.Text type="secondary" style={{ marginLeft: 8 }}>
                比例 {ratio}
              </Typography.Text>
            ) : null}
            <Typography.Text type="secondary" style={{ marginLeft: 8 }}>
              来源 {step.provider}
            </Typography.Text>
          </li>
        );
      })}
    </ol>
  );
}

function UboSection({ projectId }: { projectId: string }) {
  const [expandedIds, setExpandedIds] = useState<string[]>([]);
  const [computation, setComputation] = useState<Schemas["UboComputation"] | null>(null);

  const ubo = useQuery({
    queryKey: ["kyb", projectId, "ubo"],
    queryFn: async (): Promise<Schemas["UboResultPage"]> =>
      unwrap(
        await api.GET("/kyb/projects/{project_id}/ubo", {
          params: { path: { project_id: projectId } },
        }),
      ),
    enabled: projectId.length > 0,
  });

  const recompute = useMutation({
    mutationFn: async (): Promise<Schemas["UboComputation"]> =>
      unwrap(
        await api.POST("/kyb/projects/{project_id}/ubo", {
          params: { path: { project_id: projectId } },
        }),
      ),
    onSuccess: (result) => {
      // Keep the freshly computed owners (including cycles_truncated) instead of
      // immediately re-reading the possibly stale GET snapshot.
      setComputation(result);
    },
  });

  const items = computation?.owners ?? ubo.data?.items ?? [];
  const { listed, unrecognized } = splitOwners(items);
  const layers = missingLayers(items);
  const incomplete = (computation?.incomplete ?? ubo.data?.incomplete ?? false) || items.some((item) => item.incomplete);
  const cyclesTruncated = computation?.cycles_truncated === true;
  const computedAt = ubo.data?.computed_at ?? null;

  const togglePath = (id: string) => {
    setExpandedIds((current) =>
      current.includes(id) ? current.filter((key) => key !== id) : [...current, id],
    );
  };

  const columns: TableProps<Schemas["UboResult"]>["columns"] = [
    {
      title: "姓名",
      dataIndex: "person_name",
      render: (_, owner) => (
        <Space size={4} wrap>
          {owner.person_entity_id ? (
            <Link
              to={`/projects/${projectId}/graph?entity=${owner.person_entity_id}`}
              data-testid={`owner-link-${owner.id}`}
            >
              {owner.person_name}
            </Link>
          ) : (
            <Typography.Text data-testid={`owner-name-${owner.id}`}>
              {owner.person_name}
            </Typography.Text>
          )}
          {owner.person_entity_id ? null : (
            <Tag
              data-testid="pending-id"
              style={{ color: "#8c8c8c", borderColor: "#d9d9d9", background: "#fafafa" }}
            >
              待客户提供证件信息
            </Tag>
          )}
        </Space>
      ),
    },
    {
      title: "合计持股",
      dataIndex: "ratio",
      render: (ratio: string, owner) => (
        <Typography.Text strong data-testid={`owner-ratio-${owner.id}`}>
          {formatRatio(ratio)}
        </Typography.Text>
      ),
    },
    {
      title: "控制方式",
      dataIndex: "control_type",
      render: (type: Schemas["UboControlType"]) => (
        <Tag data-testid="control-type-tag">{controlTypeLabel(type)}</Tag>
      ),
    },
    {
      title: "数据完整性",
      dataIndex: "incomplete",
      render: (_, owner) =>
        owner.incomplete ? (
          <Space direction="vertical" size={0}>
            <Tag color="warning">结论不完整</Tag>
            {owner.missing_note ? (
              <Typography.Text type="secondary" data-testid={`owner-missing-note-${owner.id}`}>
                {owner.missing_note}
              </Typography.Text>
            ) : null}
          </Space>
        ) : (
          <Tag color="success">完整</Tag>
        ),
    },
    {
      title: "穿透路径",
      key: "path",
      render: (_, owner) => (
        <Button
          type="link"
          size="small"
          data-testid={`toggle-path-${owner.id}`}
          onClick={() => togglePath(owner.id)}
        >
          {expandedIds.includes(owner.id) ? "收起路径" : "展开路径"}
        </Button>
      ),
    },
  ];

  return (
    <Card
      title="受益所有人清单"
      data-testid="ubo-card"
      extra={
        <Space>
          <Typography.Text type="secondary" data-testid="ubo-computed-at">
            {computedAt ? `计算于 ${dayjs(computedAt).format("YYYY-MM-DD HH:mm")}` : "尚未计算"}
          </Typography.Text>
          <Button
            data-testid="recompute-ubo"
            loading={recompute.isPending}
            onClick={() => recompute.mutate()}
          >
            重新计算
          </Button>
        </Space>
      }
      style={{ marginTop: 16 }}
    >
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        {incomplete ? (
          <Alert
            data-testid="ubo-incomplete-alert"
            type="warning"
            showIcon
            message="股权链中断，结论不完整"
            description={
              <div>
                {layers.length > 0 ? (
                  <>
                    <div>缺失层：</div>
                    <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
                      {layers.map((note) => (
                        <li key={note} data-testid="missing-layer">
                          {note}
                        </li>
                      ))}
                    </ul>
                  </>
                ) : (
                  <div>部分股东层级数据缺失，已算出的受益所有人仍列在下方。</div>
                )}
                <div style={{ marginTop: 4 }}>
                  已计算的部分照常显示；补充缺失资料后可点击「重新计算」。
                </div>
              </div>
            }
          />
        ) : null}

        {cyclesTruncated ? (
          <Alert
            data-testid="ubo-cycles-alert"
            type="warning"
            showIcon
            message="存在交叉持股，比例为近似值"
          />
        ) : null}

        <ProblemAlert error={ubo.error} />
        <ProblemAlert error={recompute.error} />

        <Table<Schemas["UboResult"]>
          rowKey="id"
          size="small"
          data-testid="ubo-table"
          loading={ubo.isLoading}
          columns={columns}
          dataSource={listed}
          pagination={false}
          locale={{ emptyText: <Empty description="暂无受益所有人结果" /> }}
          rowClassName={(owner) => (owner.incomplete ? "kyb-row-incomplete" : "")}
          expandable={{
            expandedRowKeys: expandedIds,
            onExpandedRowsChange: (keys) => setExpandedIds(keys.map(String)),
            expandedRowRender: (owner) => <PathDetail owner={owner} />,
            rowExpandable: () => true,
            expandIcon: () => null,
          }}
          onRow={(owner) =>
            ({ "data-testid": `ubo-row-${owner.id}` }) as unknown as HTMLAttributes<HTMLTableRowElement>
          }
        />

        {unrecognized.length > 0 ? (
          <Typography.Paragraph type="secondary" data-testid="unrecognized-count" style={{ margin: 0 }}>
            未识别 {unrecognized.length} 人（无法识别持股比例，未列入清单）
          </Typography.Paragraph>
        ) : null}
      </Space>
    </Card>
  );
}

export default function KybPage() {
  const { id: routeProjectId } = useParams<{ id?: string }>();
  const me = useMe();
  const [uscc, setUscc] = useState("");
  const [groupId, setGroupId] = useState<string | undefined>(undefined);
  const [usccError, setUsccError] = useState<string | null>(null);
  const [groupError, setGroupError] = useState<string | null>(null);
  const [createdProjectId, setCreatedProjectId] = useState<string | null>(null);

  const create = useMutation({
    mutationFn: async (body: Schemas["KybProjectCreate"]): Promise<Schemas["Project"]> =>
      unwrap(await api.POST("/kyb/projects", { body })),
    onSuccess: (project) => {
      setCreatedProjectId(project.id);
      setUscc("");
    },
  });

  const projectId = routeProjectId ?? createdProjectId ?? "";
  const groups = me.data?.groups ?? [];
  const problem = problemOf(create.error);
  const projectExists = problem.code === "PROJECT_EXISTS";

  const submit = () => {
    const normalized = uscc.trim().toUpperCase();
    const invalidUscc = !USCC_PATTERN.test(normalized);
    setUsccError(invalidUscc ? USCC_HINT : null);
    setGroupError(groupId ? null : "请选择项目组");
    if (invalidUscc || !groupId) return;

    create.mutate({ uscc: normalized, group_id: groupId });
  };

  return (
    <div data-testid="page-kyb">
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <Card title="新建 KYB 项目" data-testid="kyb-create-card">
          <Space direction="vertical" size="middle" style={{ width: "100%" }}>
            <div>
              <Typography.Text strong>统一社会信用代码</Typography.Text>
              <Input
                data-testid="uscc-input"
                style={{ marginTop: 8 }}
                placeholder="例如 91310000MA1K000001"
                maxLength={18}
                value={uscc}
                onChange={(event) => {
                  setUscc(event.target.value);
                  if (usccError) setUsccError(null);
                }}
              />
              {usccError ? (
                <Typography.Text type="danger" data-testid="uscc-error">
                  {usccError}
                </Typography.Text>
              ) : null}
            </div>

            <div>
              <Typography.Text strong>项目组</Typography.Text>
              <div style={{ marginTop: 8 }}>
                {groups.length === 0 ? (
                  <Typography.Text type="secondary">当前用户没有可用的项目组</Typography.Text>
                ) : (
                  <Radio.Group
                    value={groupId}
                    onChange={(event) => {
                      setGroupId(event.target.value as string);
                      setGroupError(null);
                    }}
                  >
                    <Space wrap>
                      {groups.map((group) => (
                        <Radio.Button key={group.id} value={group.id} data-testid={`kyb-group-${group.code}`}>
                          {group.name}
                        </Radio.Button>
                      ))}
                    </Space>
                  </Radio.Group>
                )}
                {groupError ? (
                  <div>
                    <Typography.Text type="danger" data-testid="group-error">
                      {groupError}
                    </Typography.Text>
                  </div>
                ) : null}
              </div>
            </div>

            <div>
              <Button
                type="primary"
                data-testid="submit-kyb"
                loading={create.isPending}
                onClick={submit}
              >
                创建并计算受益所有人
              </Button>
            </div>

            {projectExists ? (
              <Alert
                data-testid="kyb-project-exists"
                type="warning"
                showIcon
                message="本机构已有该统一社会信用代码的 KYB 项目"
                description={
                  problem.existingProjectId ? (
                    <Link
                      to={`/projects/${problem.existingProjectId}`}
                      data-testid="existing-kyb-project-link"
                    >
                      打开已有项目
                    </Link>
                  ) : (
                    "如需查看，请联系项目负责人把自己加入项目组。"
                  )
                }
              />
            ) : null}
            <ProblemAlert error={projectExists ? undefined : create.error} />

            {createdProjectId ? (
              <Alert
                data-testid="kyb-created"
                type="success"
                showIcon
                message="KYB 项目已创建"
                description="系统正在补全股权链并计算受益所有人，结果会显示在下方。"
              />
            ) : null}
          </Space>
        </Card>

        {projectId ? <UboSection projectId={projectId} /> : null}
      </Space>
    </div>
  );
}
