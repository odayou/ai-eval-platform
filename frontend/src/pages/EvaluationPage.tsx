import React, { useEffect, useState, useRef, useCallback } from 'react';
import {
  Table,
  Button,
  Card,
  Checkbox,
  Form,
  Input,
  Select,
  Space,
  message,
  Tag,
  Tooltip,
  Typography,
  Progress,
  Popconfirm,
  Spin,
  Alert,
  Radio,
  Divider,
  Descriptions,
  Modal,
  Row,
  Col,
} from 'antd';
import {
  PlayCircleOutlined,
  StopOutlined,
  FileTextOutlined,
  CodeOutlined,
  CloseOutlined,
  CopyOutlined,
  EditOutlined,
  SaveOutlined,
  SettingOutlined,
  QuestionCircleOutlined,
} from '@ant-design/icons';
import { useNavigate } from 'react-router-dom';
import type { EvalTask, Dataset, EndpointTarget, EvalScenario, LLMConfig } from '../types';
import * as api from '../services/api';
import CustomParserManagerModal from '../components/resource/CustomParserManagerModal';
import {
  getMetricFieldRequirements,
  metricNeedsLLM,
  metricTypeLabel,
  scenarioNeedsLLM,
} from '../utils/metricTypes';

const { Title, Text } = Typography;
const { TextArea } = Input;

const statusColorMap: Record<string, string> = {
  pending: 'blue',
  running: 'orange',
  completed: 'green',
  failed: 'red',
  cancelled: 'default',
};

const statusLabelMap: Record<string, string> = {
  pending: '未开始',
  running: '运行中',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
};

/** 解析“只跑指定数据行”输入：逗号/空格/换行/中文标点分隔，去重并过滤非正整数 */
const parseRowIds = (text?: string): number[] => {
  const raw = String(text || '').trim();
  if (!raw) return [];
  return Array.from(
    new Set(
      raw
        .split(/[\s,，;；、]+/)
        .map(Number)
        .filter((value) => Number.isInteger(value) && value > 0)
    )
  );
};

const metricRequiredFields: Record<string, string[]> = {
  faithfulness: ['response', 'retrieved_contexts'],
  context_recall: ['retrieved_contexts', 'reference'],
  context_precision: ['user_input', 'retrieved_contexts'],
  contextual_relevancy: ['user_input', 'retrieved_contexts'],
  factual_correctness: ['response', 'reference'],
  answer_relevancy: ['user_input', 'response'],
  answer_completeness: ['response', 'reference'],
  retrieval_hit_rate: ['retrieved_context_ids', 'reference_context_ids'],
  retrieval_mrr: ['retrieved_context_ids', 'reference_context_ids'],
  task_completion: ['user_input', 'reference'],
  tool_call_accuracy: ['user_input', 'reference_tool_calls'],
  argument_correctness: ['user_input', 'reference_tool_calls'],
  step_efficiency: ['user_input', 'reference_tool_calls'],
  agent_goal_accuracy: ['user_input', 'reference'],
  topic_adherence: ['user_input', 'reference_topics'],
  turn_relevancy: ['user_input'],
  conversation_completeness: ['user_input', 'reference'],
  knowledge_retention: ['user_input'],
  role_adherence: ['user_input', 'reference_role'],
  turn_faithfulness: ['user_input', 'retrieved_contexts'],
};

const DEFAULT_DEEPSEEK_ENDPOINT_URL = 'https://api.deepseek.com/v1/chat/completions';
const DEFAULT_DEEPSEEK_AUTHORIZATION = 'Bearer xxx';
const DEFAULT_DEEPSEEK_TEST_INPUT = '请用三句话介绍一下 DeepSeek，并说明它适合做哪些 AI 应用测试。';
const DEFAULT_ENDPOINT_BODY = JSON.stringify(
  {
    model: 'deepseek-chat',
    messages: [
      {
        role: 'user',
        content: '{{user_input}}',
      },
    ],
    temperature: 0.2,
    stream: false,
  },
  null,
  2,
);

const JsonTextArea: React.FC<React.ComponentProps<typeof TextArea>> = ({ className, ...props }) => (
  <TextArea
    {...props}
    className={['json-textarea', className].filter(Boolean).join(' ')}
    spellCheck={false}
  />
);

const FormSectionTitle: React.FC<{ title: string; description?: string }> = ({ title, description }) => (
  <div className="eval-form-section-title">
    <Text strong>{title}</Text>
    {description && <Text type="secondary">{description}</Text>}
  </div>
);

const validateJsonText = (_: unknown, value?: string) => {
  if (!value?.trim()) return Promise.resolve();
  try {
    JSON.parse(value);
    return Promise.resolve();
  } catch {
    return Promise.reject(new Error('请输入合法 JSON'));
  }
};

const EvaluationPage: React.FC = () => {
  const navigate = useNavigate();
  const [tasks, setTasks] = useState<EvalTask[]>([]);
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [scenarios, setScenarios] = useState<EvalScenario[]>([]);
  const [llmConfigs, setLLMConfigs] = useState<LLMConfig[]>([]);
  const [endpointTargets, setEndpointTargets] = useState<EndpointTarget[]>([]);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [form] = Form.useForm();
  const formCardRef = useRef<HTMLDivElement>(null);
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const [consoleTaskId, setConsoleTaskId] = useState<number | null>(null);
  const [consoleLogs, setConsoleLogs] = useState('');
  const [consoleStatus, setConsoleStatus] = useState('');
  const [debugging, setDebugging] = useState(false);
  const [debugResult, setDebugResult] = useState<any>(null);
  const [debugModalOpen, setDebugModalOpen] = useState(false);
  const consoleTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const consoleEndRef = useRef<HTMLDivElement>(null);
  const consoleBoxRef = useRef<HTMLDivElement>(null);
  const userScrolledUp = useRef(false);
  const [cloneSourceTask, setCloneSourceTask] = useState<EvalTask | null>(null);
  // 编辑未开始的任务时记录任务 id；为 null 时表单走新建流程
  const [editingTaskId, setEditingTaskId] = useState<number | null>(null);
  const [rowIdCheck, setRowIdCheck] = useState<{
    total: number;
    matched: number;
    unmatched: number[];
  } | null>(null);
  const [rowIdsLoading, setRowIdsLoading] = useState(false);
  const selectedDatasetId = Form.useWatch('dataset_id', form);
  const rowIdsText = Form.useWatch('row_ids_text', form);
  const selectedScenarioId = Form.useWatch('scenario_id', form);
  const selectedEvaluationMode = Form.useWatch('evaluation_mode', form) || 'offline';
  const selectedResponseMapping = Form.useWatch('response_mapping', form);
  const [testingEndpoint, setTestingEndpoint] = useState(false);
  const [customParsers, setCustomParsers] = useState<any[]>([]);
  const [parserModalOpen, setParserModalOpen] = useState(false);


  const fetchTasks = useCallback(async () => {
    try {
      const data = await api.listEvaluations();
      const normalized = Array.isArray(data) ? data : data?.items || [];
      setTasks(normalized);
      return normalized;
    } catch {
      message.error('加载评测任务失败');
      return [];
    }
  }, []);

  const fetchOptions = useCallback(async () => {
    try {
      const [ds, sc, lc, et, ps] = await Promise.all([
        api.listDatasets(),
        api.listScenarios(),
        api.listLLMConfigs(),
        api.listEndpointTargets(),
        api.listCustomParsers().catch(() => []),
      ]);
      setDatasets(Array.isArray(ds) ? ds : []);
      setScenarios(Array.isArray(sc) ? sc : []);
      setLLMConfigs(Array.isArray(lc) ? lc : []);
      setEndpointTargets(Array.isArray(et) ? et : []);
      setCustomParsers(Array.isArray(ps) ? ps : (ps as any)?.items || []);
    } catch {
      message.error('加载选项数据失败');
    }
  }, []);

  useEffect(() => {
    setLoading(true);
    Promise.all([fetchTasks(), fetchOptions()]).finally(() =>
      setLoading(false)
    );
  }, [fetchTasks, fetchOptions]);

  useEffect(() => {
    const hasRunning = tasks.some(
      (t) => t.status === 'pending' || t.status === 'running'
    );
    if (hasRunning) {
      timerRef.current = setInterval(fetchTasks, 1000);
    }
    return () => {
      if (timerRef.current) {
        clearInterval(timerRef.current);
        timerRef.current = null;
      }
    };
  }, [tasks, fetchTasks]);

  const openConsole = (taskId: number) => {
    setConsoleTaskId(taskId);
    setConsoleLogs('');
    setConsoleStatus('');
    userScrolledUp.current = false;
  };

  const closeConsole = () => {
    setConsoleTaskId(null);
    setConsoleLogs('');
    if (consoleTimerRef.current) {
      clearInterval(consoleTimerRef.current);
      consoleTimerRef.current = null;
    }
  };

  // 只把用户填写的少量 id 交给后端校验，不拉取数据集全部行 id
  useEffect(() => {
    const ids = parseRowIds(rowIdsText);
    if (!selectedDatasetId || !ids.length) {
      setRowIdCheck(null);
      return;
    }
    let cancelled = false;
    setRowIdsLoading(true);
    const timer = setTimeout(() => {
      api
        .checkDatasetRowIds(selectedDatasetId, ids)
        .then((result) => {
          if (!cancelled) {
            setRowIdCheck({
              total: ids.length,
              matched: result.valid?.length || 0,
              unmatched: result.invalid || [],
            });
          }
        })
        .catch(() => {
          if (!cancelled) setRowIdCheck(null);
        })
        .finally(() => {
          if (!cancelled) setRowIdsLoading(false);
        });
    }, 300);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [selectedDatasetId, rowIdsText]);

  useEffect(() => {
    if (consoleTaskId === null) return;

    const pollLogs = async () => {
      try {
        const data = await api.getEvaluationLogs(consoleTaskId);
        setConsoleLogs(data.logs || '');
        setConsoleStatus(data.status || '');
        if (!userScrolledUp.current && consoleBoxRef.current) {
          setTimeout(() => {
            const box = consoleBoxRef.current;
            if (box) box.scrollTop = box.scrollHeight;
          }, 100);
        }
      } catch { /* ignore */ }
    };

    pollLogs();
    consoleTimerRef.current = setInterval(pollLogs, 1000);

    return () => {
      if (consoleTimerRef.current) {
        clearInterval(consoleTimerRef.current);
        consoleTimerRef.current = null;
      }
    };
  }, [consoleTaskId]);

  /**
   * 统一整理提交参数：确定性场景显式不带 Judge LLM；
   * TLS 开关未勾选/undefined 一律按“校验”处理，与后端默认保持一致。
   */
  const buildSubmitPayload = (values: any, judgeRequired: boolean, draft = false) => {
    const payload: Record<string, any> = { ...values };
    // “指定行 ID”是输入框文本，提交时转成 id 数组；留空表示全量
    const rowIds = parseRowIds(payload.row_ids_text);
    delete payload.row_ids_text;
    if (rowIds.length) {
      payload.row_ids = rowIds;
    }
    if (!judgeRequired) {
      payload.llm_config_id = payload.llm_config_id ?? null;
    }
    if (payload.evaluation_mode === 'endpoint') {
      payload.target_config = {
        ...(payload.target_config || {}),
        verify_ssl: payload.target_config?.verify_ssl !== false,
      };
    }
    if (draft) {
      payload.auto_run = false;
    } else {
      delete payload.auto_run;
    }
    return payload;
  };

  const handleCreate = async (draft = false) => {
    try {
      const values = await form.validateFields();
      const compatibility = getSelectionCompatibility(values.dataset_id, values.scenario_id);
      if (!compatibility.ok) {
        message.error(compatibility.message);
        return;
      }
      if (rowIdsLoading) {
        message.warning('正在校验行 ID，请稍候再试');
        return;
      }
      if (rowIdCheck && rowIdCheck.matched === 0) {
        message.error('指定的行 ID 均不在当前数据集中，请检查后重试');
        return;
      }
      setSubmitting(true);
      const payload = buildSubmitPayload(values, judgeLLMRequired, draft);
      if (editingTaskId) {
        const updated = await api.updateEvaluation(editingTaskId, payload);
        message.success('任务已保存，可稍后执行');
        setTasks((prev) => prev.map((t) => (t.id === updated.id ? updated : t)));
        setEditingTaskId(null);
        form.resetFields();
        fetchTasks();
        return;
      }
      const created = await api.createEvaluation(payload);
      message.success(draft ? '已保存为草稿（未开始）' : '评测任务已创建');
      form.resetFields();
      setCloneSourceTask(null);
      setTasks((prev) => [created, ...prev.filter((t) => t.id !== created.id)]);
      fetchTasks();
      if (!draft) {
        openConsole(created.id);
      }
    } catch (error: any) {
      const detail = error?.response?.data?.detail;
      message.error(
        typeof detail === 'string' ? detail : draft ? '保存草稿失败' : '创建评测失败'
      );
    } finally {
      setSubmitting(false);
    }
  };

  const handleStart = async (id: number) => {
    try {
      await api.startEvaluation(id);
      message.success('评测已启动');
      fetchTasks();
      openConsole(id);
    } catch (error: any) {
      const detail = error?.response?.data?.detail;
      message.error(typeof detail === 'string' ? detail : '启动失败');
    }
  };

  const handleDebugEvaluation = async () => {
    try {
      const values = await form.validateFields();
      const compatibility = getSelectionCompatibility(values.dataset_id, values.scenario_id);
      if (!compatibility.ok) {
        message.error(compatibility.message);
        return;
      }
      setDebugging(true);
      const result = await api.debugEvaluation(buildSubmitPayload(values, judgeLLMRequired));
      setDebugResult(result);
      setDebugModalOpen(true);
      if (result.success) {
        message.success('评测流程验证通过');
      } else {
        message.warning('评测流程验证完成，但存在错误或风险');
      }
    } catch (error: any) {
      const detail = error?.response?.data?.detail;
      message.error(typeof detail === 'string' ? detail : '评测流程验证失败');
    } finally {
      setDebugging(false);
    }
  };

  const handleCancel = async (id: number) => {
    try {
      await api.cancelEvaluation(id);
      message.success('已取消评测');
      fetchTasks();
    } catch {
      message.error('取消失败');
    }
  };

  const fillFormFromTask = (task: EvalTask, name: string) => {
    form.setFieldsValue({
      name,
      dataset_id: task.dataset_id,
      row_ids_text: task.row_ids?.length ? task.row_ids.join(', ') : '',
      scenario_id: task.scenario_id,
      llm_config_id: task.llm_config_id,
      evaluation_mode: task.evaluation_mode || 'offline',
      endpoint_target_id: task.endpoint_target_id,
      target_config: task.target_config,
      response_mapping: task.response_mapping,
      result_save_mode: task.result_save_mode || 'task_only',
    });
    setTimeout(() => {
      formCardRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }, 0);
  };

  const handleClone = (task: EvalTask) => {
    const timestamp = new Date().toLocaleString('zh-CN', {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    });
    fillFormFromTask(task, `${task.name} 复跑 ${timestamp}`);
    setCloneSourceTask(task);
    setEditingTaskId(null);
    message.success('已复制任务配置，可修改后执行，或保存为草稿稍后再执行');
  };

  const handleEditTask = (task: EvalTask) => {
    fillFormFromTask(task, task.name);
    setCloneSourceTask(null);
    setEditingTaskId(task.id);
    message.success('正在编辑未开始的任务，修改后点「保存修改」');
  };

  const getTaskPercent = (task: EvalTask) => {
    if (task.total_rows && task.total_rows > 0) {
      return Math.min(100, Math.round((task.completed_rows / task.total_rows) * 100));
    }
    return Math.round((task.progress || 0) * 100);
  };

  const getTaskCountText = (task: EvalTask) => {
    const completed = task.completed_rows || 0;
    const total = task.total_rows || 0;
    return total > 0 ? `${completed}/${total}` : `${completed}/-`;
  };

  const getProgressStatus = (status: string): 'active' | 'success' | 'exception' | 'normal' => {
    if (status === 'completed') return 'success';
    if (status === 'failed') return 'exception';
    if (status === 'running') return 'active';
    return 'normal';
  };

  const progressTask =
    (consoleTaskId ? tasks.find((t) => t.id === consoleTaskId) : undefined) ||
    tasks.find((t) => t.status === 'running');

  const getSelectionCompatibility = (datasetId?: number, scenarioId?: number) => {
    const dataset = datasets.find((d) => d.id === datasetId);
    const scenario = scenarios.find((s) => s.id === scenarioId);
    if (!dataset || !scenario) {
      return { ok: true, message: '' };
    }

    if (dataset.sample_type !== scenario.sample_type) {
      return {
        ok: false,
        message: `样本类型不匹配：数据集是 ${dataset.sample_type}，场景需要 ${scenario.sample_type}`,
      };
    }

    const datasetFields = new Set((dataset.field_schema || []).map((field) => field.name));
    const requiredDatasetFields = new Set<string>();
    const runtimeFields = new Set<string>();
    (scenario.metrics || []).forEach((scenarioMetric) => {
      const metricName = scenarioMetric.metric_definition?.name;
      (metricName ? metricRequiredFields[metricName] || [] : []).forEach((field) => requiredDatasetFields.add(field));
      const requirement = getMetricFieldRequirements(scenarioMetric.metric_definition);
      requirement.datasetFields.forEach((field) => requiredDatasetFields.add(field));
      requirement.runtimeFields.forEach((field) => runtimeFields.add(field));
    });
    const producedFields = getEndpointProducedFields();
    const hasCustomParser = Boolean(getEndpointMapping().custom_parser);
    const missingDatasetFields = Array.from(requiredDatasetFields).filter((field) => !datasetFields.has(field));
    // 待比对字段：接口模式下可由响应映射或自定义解析器运行时产出
    const missingRuntimeFields = Array.from(runtimeFields).filter((field) => {
      if (datasetFields.has(field)) return false;
      if (selectedEvaluationMode !== 'endpoint') return true;
      return !producedFields.has(field) && !hasCustomParser;
    });

    if (missingDatasetFields.length > 0) {
      return {
        ok: false,
        message: `数据集缺少当前场景必需字段：${missingDatasetFields.join(', ')}`,
      };
    }
    if (missingRuntimeFields.length > 0) {
      return {
        ok: false,
        message: selectedEvaluationMode === 'endpoint'
          ? `字段 ${missingRuntimeFields.join(', ')} 需要由被测接口产出，请在「被测接口」配置响应字段映射或自定义解析器抽出该字段`
          : `数据集缺少当前场景必需字段：${missingRuntimeFields.join(', ')}（已有结果评测模式下该字段必须来自数据集）`,
      };
    }

    return {
      ok: true,
      message: hasCustomParser && selectedEvaluationMode === 'endpoint'
        ? '已配置自定义解析器，字段将在运行时由解析器产出，建议先点「验证流程」确认抽取结果。'
        : '数据集字段满足当前场景的核心指标要求。',
    };
  };

  const getEndpointMapping = () =>
    (selectedResponseMapping || form.getFieldValue('response_mapping') || {}) as Record<string, any>;

  const getEndpointProducedFields = () => {
    const mapping = selectedResponseMapping || form.getFieldValue('response_mapping') || {};
    const produced = new Set<string>();
    if (mapping.response_path) produced.add('response');
    if (mapping.retrieved_contexts_path) produced.add('retrieved_contexts');
    if (mapping.tool_calls_path) produced.add('tool_calls');
    if (mapping.retrieved_context_ids_path) produced.add('retrieved_context_ids');
    return produced;
  };

  const handleTestEndpoint = async () => {
    try {
      const values = await form.validateFields([
        ['target_config', 'endpoint_url'],
        ['target_config', 'transport_mode'],
        ['target_config', 'request_body_template'],
      ]);
      setTestingEndpoint(true);
      const rowData = {
        user_input: form.getFieldValue('endpoint_test_user_input') || DEFAULT_DEEPSEEK_TEST_INPUT,
      };
      const result = await api.testEvaluationEndpoint({
        endpoint_target_id: form.getFieldValue('endpoint_target_id'),
        target_config: {
          ...(form.getFieldValue('target_config') || {}),
          request_body_template: form.getFieldValue(['target_config', 'request_body_template']) || DEFAULT_ENDPOINT_BODY,
          verify_ssl: form.getFieldValue(['target_config', 'verify_ssl']) !== false,
        },
        response_mapping: form.getFieldValue('response_mapping') || {},
        row_data: rowData,
      });
      if (result.success) {
        Modal.success({
          width: 760,
          title: '接口试跑成功',
          content: (
            <Space direction="vertical" style={{ width: '100%' }} size={12}>
              <div>
                <Text strong>请求体</Text>
                <pre style={{ maxHeight: 160, overflow: 'auto', whiteSpace: 'pre-wrap' }}>{JSON.stringify(result.request_body, null, 2)}</pre>
              </div>
              <div>
                <Text strong>解析字段</Text>
                <pre style={{ maxHeight: 160, overflow: 'auto', whiteSpace: 'pre-wrap' }}>{JSON.stringify(result.extracted_fields || {}, null, 2)}</pre>
              </div>
              {result.mapping_errors && Object.keys(result.mapping_errors).length > 0 && (
                <Alert type="warning" showIcon message="字段映射提示" description={JSON.stringify(result.mapping_errors)} />
              )}
            </Space>
          ),
        });
      } else {
        message.error(`接口试跑失败: ${result.message}`);
      }
    } catch {
      message.error('请先补全接口地址和请求模板');
    } finally {
      setTestingEndpoint(false);
    }
  };

  const applyEndpointTarget = (targetId?: number) => {
    const target = endpointTargets.find((item) => item.id === targetId);
    if (!target) return;
    form.setFieldsValue({
      endpoint_target_id: target.id,
      target_config: {
        endpoint_url: target.endpoint_url,
        transport_mode: target.transport_mode || 'json',
        authorization: '',
        extra_headers: target.extra_headers || '{}',
        request_body_template: target.request_body_template || DEFAULT_ENDPOINT_BODY,
        verify_ssl: target.verify_ssl !== false,
      },
      response_mapping: {
        response_path: target.response_mapping?.response_path || 'choices.0.message.content',
        retrieved_contexts_path: target.response_mapping?.retrieved_contexts_path || '',
        retrieved_context_ids_path: target.response_mapping?.retrieved_context_ids_path || '',
        tool_calls_path: target.response_mapping?.tool_calls_path || '',
        // 保留接口上已配置的自定义解析器，否则抽出的业务字段会丢失
        custom_parser: (target.response_mapping as any)?.custom_parser || '',
      },
      endpoint_test_user_input: target.default_test_input || DEFAULT_DEEPSEEK_TEST_INPUT,
    });
  };

  const selectionCompatibility = getSelectionCompatibility(selectedDatasetId, selectedScenarioId);
  const selectedScenario = scenarios.find((s) => s.id === selectedScenarioId);
  const customPromptCount = (selectedScenario?.metrics || []).filter((m) => m.prompt_override).length;
  // 场景里只要还有 LLM 类指标就必须选 Judge LLM；全确定性场景可以留空
  const scenarioNeedsJudgeLLM = scenarioNeedsLLM(selectedScenario);
  const judgeLLMRequired = !selectedScenario || scenarioNeedsJudgeLLM;

  const columns = [
    { title: '任务名称', dataIndex: 'name', key: 'name', width: 180 },
    {
      title: '数据集',
      key: 'dataset',
      width: 140,
      render: (_: unknown, record: EvalTask) =>
        record.dataset?.name ||
        datasets.find((d) => d.id === record.dataset_id)?.name ||
        '-',
    },
    {
      title: '场景',
      key: 'scenario',
      width: 140,
      render: (_: unknown, record: EvalTask) =>
        record.scenario_snapshot?.name ||
        record.scenario?.name ||
        scenarios.find((s) => s.id === record.scenario_id)?.name ||
        '-',
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 100,
      render: (v: string) => (
        <Tag color={statusColorMap[v] || 'default'}>
          {statusLabelMap[v] || v}
        </Tag>
      ),
    },
    {
      title: '进度',
      key: 'progress',
      width: 200,
      render: (_: unknown, record: EvalTask) => (
        <Space>
          <Progress
            percent={getTaskPercent(record)}
            size="small"
            style={{ width: 120 }}
            status={getProgressStatus(record.status)}
          />
          <span style={{ fontSize: 12, color: '#999' }}>
            {getTaskCountText(record)}
          </span>
        </Space>
      ),
    },
    {
      title: '创建时间',
      dataIndex: 'created_at',
      key: 'created_at',
      width: 180,
      render: (v: string) => new Date(v).toLocaleString('zh-CN'),
    },
    {
      title: '操作',
      key: 'actions',
      width: 240,
      render: (_: unknown, record: EvalTask) => (
        <Space>
          <Tag color={(record.evaluation_mode || 'offline') === 'endpoint' ? 'purple' : 'default'}>
            {(record.evaluation_mode || 'offline') === 'endpoint' ? '接口评测' : '已有结果'}
          </Tag>
          <Button
            size="small"
            type="link"
            icon={<CopyOutlined />}
            onClick={() => handleClone(record)}
          >
            克隆
          </Button>
          {record.status === 'pending' && (
            <>
              <Button
                size="small"
                type="link"
                icon={<EditOutlined />}
                onClick={() => handleEditTask(record)}
              >
                编辑
              </Button>
              <Button
                size="small"
                type="link"
                icon={<PlayCircleOutlined />}
                onClick={() => handleStart(record.id)}
              >
                执行
              </Button>
            </>
          )}
          <Button
            size="small"
            type="link"
            icon={<CodeOutlined />}
            onClick={() => openConsole(record.id)}
          >
            日志
          </Button>
          {record.status === 'completed' && (
            <Button
              size="small"
              type="link"
              icon={<FileTextOutlined />}
              onClick={() => navigate(`/reports/${record.id}`)}
            >
              报告
            </Button>
          )}
          {(record.status === 'running' || record.status === 'pending') && (
            <Popconfirm
              title="确认取消此评测？"
              onConfirm={() => handleCancel(record.id)}
            >
              <Button size="small" danger icon={<StopOutlined />}>
                取消
              </Button>
            </Popconfirm>
          )}
        </Space>
      ),
    },
  ];

  const renderJsonBlock = (value: any) => (
    <pre
      style={{
        maxHeight: 280,
        overflow: 'auto',
        whiteSpace: 'pre-wrap',
        wordBreak: 'break-word',
        background: '#f5f5f5',
        borderRadius: 6,
        padding: 12,
        margin: 0,
      }}
    >
      {typeof value === 'string' ? value : JSON.stringify(value ?? {}, null, 2)}
    </pre>
  );

  return (
    <Spin spinning={loading}>
      <Title level={4}>评测执行</Title>

      <div ref={formCardRef}>
      <Card
        className="eval-create-card"
        title={
          <Space direction="vertical" size={2}>
            <Text strong>
              {editingTaskId
                ? `编辑未开始的任务 #${editingTaskId}`
                : cloneSourceTask
                  ? `克隆评测任务 #${cloneSourceTask.id}`
                  : '新建评测'}
            </Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {selectedScenario && !judgeLLMRequired
                ? '当前场景为确定性指标场景：Judge LLM 可留空，接口评测可在下方配置请求与字段映射。'
                : '选择数据集、评测场景和 Judge LLM，接口评测可在下方配置请求与字段映射。'}
            </Text>
          </Space>
        }
        style={{ marginBottom: 24 }}
        extra={(cloneSourceTask || editingTaskId) && (
          <Button
            size="small"
            onClick={() => {
              form.resetFields();
              setCloneSourceTask(null);
              setEditingTaskId(null);
            }}
          >
            {editingTaskId ? '取消编辑' : '取消克隆'}
          </Button>
        )}
      >
        {cloneSourceTask && (
          <Alert
            style={{ marginBottom: 12 }}
            type="info"
            showIcon
            message="已从历史任务复制配置"
            description={`来源任务：${cloneSourceTask.name}。可修改后点击“开始评测”生成新任务，或点“保存为草稿”先不执行。`}
          />
        )}
        {editingTaskId && (
          <Alert
            style={{ marginBottom: 12 }}
            type="info"
            showIcon
            message="正在编辑一个未开始的任务"
            description="点“保存修改”后配置立即生效；确认无误后到任务列表点“执行”。已开始或已结束的任务不可编辑。"
          />
        )}
        <Form
          form={form}
          layout="vertical"
          className="eval-create-form"
          initialValues={{
            evaluation_mode: 'offline',
            result_save_mode: 'task_only',
            target_config: {
              endpoint_url: DEFAULT_DEEPSEEK_ENDPOINT_URL,
              transport_mode: 'json',
              authorization: DEFAULT_DEEPSEEK_AUTHORIZATION,
              request_body_template: DEFAULT_ENDPOINT_BODY,
              extra_headers: '{}',
              verify_ssl: true,
            },
            response_mapping: {
              response_path: 'choices.0.message.content',
            },
            endpoint_test_user_input: DEFAULT_DEEPSEEK_TEST_INPUT,
          }}
        >
          <FormSectionTitle title="基础配置" description="这些配置会在任务创建时冻结，后续报告按这次快照展示。" />
          <Row gutter={16}>
            <Col span={6}>
              <Form.Item name="evaluation_mode" label="评测类型">
                <Radio.Group
                  optionType="button"
                  buttonStyle="solid"
                  className="eval-mode-switch"
                  options={[
                    { label: '已有结果评测', value: 'offline' },
                    { label: '接口实时评测', value: 'endpoint' },
                  ]}
                />
              </Form.Item>
            </Col>
            <Col span={6}>
              <Form.Item
                name="name"
                label="任务名称"
                rules={[{ required: true, message: '请输入名称' }]}
              >
                <Input placeholder="评测任务名称" />
              </Form.Item>
            </Col>
            <Col span={6}>
              <Form.Item
                name="dataset_id"
                label="数据集"
                rules={[{ required: true, message: '请选择数据集' }]}
              >
                <Select
                  placeholder="选择数据集"
                  options={datasets.map((d) => ({
                    label: `${d.name} · ${d.sample_type} · ${d.row_count} 条`,
                    value: d.id,
                  }))}
                />
              </Form.Item>
            </Col>
            <Col span={6}>
              <Form.Item
                name="scenario_id"
                label="评测场景"
                rules={[{ required: true, message: '请选择场景' }]}
              >
                <Select
                  placeholder="选择评测场景"
                  options={scenarios.map((s) => ({
                    label: `${s.name} · ${s.scene_type}`,
                    value: s.id,
                  }))}
                />
              </Form.Item>
            </Col>
            <Col span={6}>
              <Form.Item
                name="llm_config_id"
                label="Judge LLM"
                tooltip={judgeLLMRequired
                  ? '用于给 LLM 类指标打分的模型'
                  : '当前场景全部为确定性指标，不会调用该模型'}
                extra={judgeLLMRequired ? undefined : (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    当前场景指标均为确定性指标（确定性匹配、检索命中率等），不需要 Judge LLM，可留空
                  </Text>
                )}
                rules={judgeLLMRequired ? [{ required: true, message: '请选择 LLM' }] : []}
              >
                <Select
                  allowClear
                  placeholder={judgeLLMRequired ? '选择 LLM 配置' : '可选：当前场景不需要 Judge LLM'}
                  options={llmConfigs.map((c) => ({
                    label: `${c.name} (${c.model_name})`,
                    value: c.id,
                  }))}
                />
              </Form.Item>
            </Col>
          </Row>

          <Row gutter={16}>
            <Col span={24}>
              <Form.Item
                name="row_ids_text"
                label="只跑指定数据行（可选）"
                tooltip="填写数据集详情页里的行 ID，可用逗号、空格或换行分隔，支持任意不连续的 ID；留空则跑全量"
                extra="行 ID 在数据集详情页第一列可见，导出文件的 id 列也是它。例如：3, 7, 12。输入后会自动校验这些 ID 是否存在于所选数据集。"
              >
                <Input.TextArea rows={2} placeholder="例如：3, 7, 12（留空 = 跑全量）" />
              </Form.Item>
            </Col>
          </Row>

          {selectedEvaluationMode === 'endpoint' && (
            <div className="eval-endpoint-panel">
              <FormSectionTitle title="被测接口" description="保存过的接口可直接套用，也可以在这里临时覆盖请求配置。" />
              <Row gutter={16}>
                <Col span={7}>
                  <Form.Item name="endpoint_target_id" label="选择已保存接口">
                    <Select
                      allowClear
                      showSearch
                      optionFilterProp="label"
                      placeholder="选择后自动填充接口配置"
                      onChange={(value) => applyEndpointTarget(value)}
                      options={endpointTargets.map((target) => ({
                        label: `${target.name} · ${target.transport_mode.toUpperCase()}`,
                        value: target.id,
                      }))}
                    />
                  </Form.Item>
                </Col>
                <Col span={9}>
                  <Form.Item
                    name={['target_config', 'endpoint_url']}
                    label="接口地址"
                    rules={[{ required: true, message: '请填写接口地址' }]}
                  >
                    <Input placeholder={DEFAULT_DEEPSEEK_ENDPOINT_URL} />
                  </Form.Item>
                </Col>
                <Col span={4}>
                  <Form.Item name={['target_config', 'transport_mode']} label="返回方式">
                    <Select
                      options={[
                        { label: 'JSON', value: 'json' },
                        { label: 'SSE 流式', value: 'sse' },
                      ]}
                    />
                  </Form.Item>
                </Col>
                <Col span={4}>
                  <Form.Item name="result_save_mode" label="结果保存">
                    <Select
                      options={[
                        { label: '任务结果', value: 'task_only' },
                        { label: '回写数据集', value: 'write_back' },
                      ]}
                    />
                  </Form.Item>
                </Col>
                <Col span={8}>
                  <Form.Item name={['target_config', 'authorization']} label="Authorization">
                    <Input placeholder={DEFAULT_DEEPSEEK_AUTHORIZATION} />
                  </Form.Item>
                </Col>
              </Row>

              <Row gutter={16}>
                <Col span={7}>
                  <Form.Item
                    name={['target_config', 'extra_headers']}
                    label="附加 Headers(JSON)"
                    rules={[{ validator: validateJsonText }]}
                  >
                    <JsonTextArea autoSize={{ minRows: 7, maxRows: 12 }} placeholder={'{\n  "X-Trace-Id": "{{row_id}}"\n}'} />
                  </Form.Item>
                </Col>
                <Col span={10}>
                  <Form.Item
                    name={['target_config', 'request_body_template']}
                    label="请求体模板(JSON)"
                    rules={[
                      { required: true, message: '请填写请求体模板' },
                      { validator: validateJsonText },
                    ]}
                  >
                    <JsonTextArea autoSize={{ minRows: 7, maxRows: 12 }} />
                  </Form.Item>
                </Col>
                <Col span={7}>
                  <Form.Item name="endpoint_test_user_input" label="试跑输入">
                    <TextArea
                      placeholder="输入一条测试问题"
                      autoSize={{ minRows: 7, maxRows: 12 }}
                    />
                  </Form.Item>
                </Col>
              </Row>

              <Form.Item
                name={['target_config', 'verify_ssl']}
                valuePropName="checked"
                style={{ marginBottom: 8 }}
              >
                <Checkbox>
                  校验 TLS 证书（HTTPS）
                  <Tooltip title="接口报 CERTIFICATE_VERIFY_FAILED（内网自签/缺根证书）时，可取消勾选跳过校验。">
                    <QuestionCircleOutlined style={{ marginLeft: 6, color: '#8c8c8c' }} />
                  </Tooltip>
                </Checkbox>
              </Form.Item>

              <Divider orientation="left" style={{ margin: '4px 0 16px' }}>响应字段映射</Divider>
              <Row gutter={16} align="bottom">
                <Col span={5}>
                  <Form.Item name={['response_mapping', 'response_path']} label="回答字段">
                    <Input placeholder="choices.0.message.content" />
                  </Form.Item>
                </Col>
                <Col span={5}>
                  <Form.Item name={['response_mapping', 'retrieved_contexts_path']} label="上下文字段">
                    <Input placeholder="data.contexts" />
                  </Form.Item>
                </Col>
                <Col span={5}>
                  <Form.Item name={['response_mapping', 'retrieved_context_ids_path']} label="检索ID字段">
                    <Input placeholder="data.context_ids" />
                  </Form.Item>
                </Col>
                <Col span={5}>
                  <Form.Item name={['response_mapping', 'tool_calls_path']} label="工具调用字段">
                    <Input placeholder="trace.tool_calls" />
                  </Form.Item>
                </Col>
                <Col span={4}>
                  <Form.Item label="连通性">
                    <Button block loading={testingEndpoint} onClick={handleTestEndpoint}>
                      测试接口
                    </Button>
                  </Form.Item>
                </Col>
              </Row>
              <Row gutter={16} align="bottom">
                <Col span={8}>
                  <Form.Item
                    name={['response_mapping', 'custom_parser']}
                    label="自定义解析器"
                    tooltip="接口返回不是标准 JSON 时使用，解析结果会作为字段参与评分（如抽出 demandType）"
                  >
                    <Select
                      allowClear
                      showSearch
                      optionFilterProp="label"
                      placeholder="可选：用于解析非标准 JSON 响应"
                      options={customParsers.map((parser: any) => ({
                        label: parser.description ? `${parser.name} · ${parser.description}` : parser.name,
                        value: parser.name,
                      }))}
                    />
                  </Form.Item>
                </Col>
                <Col span={4}>
                  <Form.Item label="解析器">
                    <Button block icon={<SettingOutlined />} onClick={() => setParserModalOpen(true)}>
                      管理解析器
                    </Button>
                  </Form.Item>
                </Col>
              </Row>
              <Alert
                style={{ marginBottom: 4 }}
                type="info"
                showIcon
                message="接口实时评测会先逐条调用业务接口，再把映射出的字段交给现有指标评分。"
                description="默认只保存到本次任务结果；选择回写数据集时，会把 response、retrieved_contexts、tool_calls 等映射结果补充回原始数据行。"
              />
            </div>
          )}

          <div className="eval-create-actions">
            <Space>
              <Button
                icon={<CodeOutlined />}
                loading={debugging}
                disabled={!selectionCompatibility.ok}
                onClick={handleDebugEvaluation}
              >
                评测流程验证
              </Button>
              {!editingTaskId && (
                <Button
                  icon={<SaveOutlined />}
                  loading={submitting}
                  disabled={!selectionCompatibility.ok}
                  onClick={() => handleCreate(true)}
                >
                  保存为草稿
                </Button>
              )}
              <Button
                type="primary"
                icon={editingTaskId ? <SaveOutlined /> : <PlayCircleOutlined />}
                loading={submitting}
                disabled={!selectionCompatibility.ok}
                onClick={() => handleCreate(false)}
              >
                {editingTaskId ? '保存修改' : '开始评测'}
              </Button>
            </Space>
          </div>
        </Form>
        {selectedDatasetId && selectedScenarioId && (
          <Alert
            style={{ marginTop: 12 }}
            type={selectionCompatibility.ok ? 'success' : 'warning'}
            showIcon
            message={selectionCompatibility.ok ? '数据集与场景字段匹配' : '数据集与场景不匹配'}
            description={
              <span>
                {selectionCompatibility.message}
                {selectionCompatibility.ok && customPromptCount > 0 && (
                  <span> 当前场景包含 {customPromptCount} 个业务自定义评测提示词，新建任务会冻结这些评测口径。</span>
                )}
              </span>
            }
          />
        )}
        {rowIdsLoading && (
          <Alert style={{ marginTop: 12 }} type="info" showIcon message="正在校验指定的行 ID..." />
        )}
        {!rowIdsLoading && rowIdCheck && (
          <Alert
            style={{ marginTop: 12 }}
            type={
              rowIdCheck.unmatched.length === 0
                ? 'success'
                : rowIdCheck.matched === 0
                  ? 'error'
                  : 'warning'
            }
            showIcon
            message={
              rowIdCheck.unmatched.length === 0
                ? `行 ID 校验通过：${rowIdCheck.total} 个 ID 均在当前数据集中`
                : rowIdCheck.matched === 0
                  ? '所有指定的行 ID 都不在当前数据集中'
                  : `${rowIdCheck.unmatched.length} 个行 ID 不在当前数据集中`
            }
            description={
              rowIdCheck.unmatched.length === 0
                ? '执行时将按数据集原有顺序运行这些行。'
                : `不存在的 ID：${rowIdCheck.unmatched.slice(0, 20).join(', ')}${rowIdCheck.unmatched.length > 20 ? ' …' : ''}。${
                    rowIdCheck.matched > 0
                      ? `其余 ${rowIdCheck.matched} 个有效 ID 会正常执行，这些无效 ID 将被忽略。`
                      : '请修正后再保存或执行。'
                  }`
            }
          />
        )}
      </Card>
      </div>

      {progressTask && (
        <Card
          title="当前评测进度"
          style={{ marginBottom: 24, borderColor: '#d6e4ff' }}
          extra={
            <Tag color={statusColorMap[progressTask.status] || 'default'}>
              {statusLabelMap[progressTask.status] || progressTask.status}
            </Tag>
          }
        >
          <Space direction="vertical" style={{ width: '100%' }} size={12}>
            <Space wrap>
              <Text strong>{progressTask.name}</Text>
              <Text type="secondary">
                总计 {progressTask.total_rows || 0} 条，已完成 {progressTask.completed_rows || 0} 条
              </Text>
              {progressTask.status === 'running' && (
                <Text type="secondary">每 1 秒自动刷新一次</Text>
              )}
            </Space>
            <Progress
              percent={getTaskPercent(progressTask)}
              status={getProgressStatus(progressTask.status)}
              strokeWidth={12}
            />
            {progressTask.error_message && (
              <Text type="danger">{progressTask.error_message}</Text>
            )}
          </Space>
        </Card>
      )}

      <Card title="评测历史记录" style={{ marginBottom: 24 }}>
        <Table
          rowKey="id"
          columns={columns}
          dataSource={tasks}
          pagination={{
            pageSize: 10,
            showTotal: (t) => `共 ${t} 条`,
          }}
        />
      </Card>

      <CustomParserManagerModal
        open={parserModalOpen}
        onCancel={() => setParserModalOpen(false)}
        onChanged={() => {
          api.listCustomParsers()
            .then((ps: any) => setCustomParsers(Array.isArray(ps) ? ps : ps?.items || []))
            .catch(() => undefined);
        }}
      />

      <Modal
        title="评测流程验证结果"
        open={debugModalOpen}
        onCancel={() => setDebugModalOpen(false)}
        footer={<Button type="primary" onClick={() => setDebugModalOpen(false)}>知道了</Button>}
        width={980}
      >
        {debugResult && (
          <Space direction="vertical" size={16} style={{ width: '100%' }}>
            <Alert
              type={debugResult.success ? 'success' : 'warning'}
              showIcon
              message={debugResult.message || (debugResult.success ? '验证通过' : '验证存在风险')}
              description={
                <Space wrap>
                  <Tag color={debugResult.is_pass ? 'green' : 'red'}>
                    {debugResult.is_pass ? '样本通过' : '样本不通过'}
                  </Tag>
                  <Text type="secondary">耗时 {debugResult.execution_time_ms || 0} ms</Text>
                  <Text type="secondary">
                    样本行 #{debugResult.dataset_row?.row_index ?? '-'}
                  </Text>
                </Space>
              }
            />
            {debugResult.errors?.length > 0 && (
              <Alert
                type="error"
                showIcon
                message="错误"
                description={debugResult.errors.join('；')}
              />
            )}
            {debugResult.warnings?.length > 0 && (
              <Alert
                type="warning"
                showIcon
                message="风险提示"
                description={debugResult.warnings.join('；')}
              />
            )}

            <Card size="small" title="1. 样本输入">
              {renderJsonBlock(debugResult.dataset_row?.data || debugResult.row_data)}
            </Card>

            {debugResult.endpoint_trace && (
              <Card size="small" title="2. 被测接口调用结果">
                <Space direction="vertical" size={12} style={{ width: '100%' }}>
                  <Descriptions size="small" column={3}>
                    <Descriptions.Item label="状态">{debugResult.endpoint_trace.status || '-'}</Descriptions.Item>
                    <Descriptions.Item label="HTTP 状态码">{debugResult.endpoint_trace.status_code || '-'}</Descriptions.Item>
                    <Descriptions.Item label="耗时">{debugResult.endpoint_trace.latency_ms || '-'} ms</Descriptions.Item>
                  </Descriptions>
                  <Text strong>请求体</Text>
                  {renderJsonBlock(debugResult.endpoint_trace.request_body)}
                  <Text strong>映射字段</Text>
                  {renderJsonBlock(debugResult.endpoint_trace.extracted_fields)}
                  {debugResult.endpoint_trace.mapping_errors && Object.keys(debugResult.endpoint_trace.mapping_errors).length > 0 && (
                    <Alert type="warning" showIcon message="字段映射提示" description={JSON.stringify(debugResult.endpoint_trace.mapping_errors)} />
                  )}
                  <Text strong>原始响应</Text>
                  {renderJsonBlock(debugResult.endpoint_trace.raw_response || debugResult.endpoint_trace.error)}
                </Space>
              </Card>
            )}

            <Card size="small" title="3. Judge Prompt 与返回结果">
              <Space direction="vertical" size={16} style={{ width: '100%' }}>
                {(debugResult.judge_traces || []).map((trace: any) => (
                  <Card
                    key={trace.metric_name}
                    size="small"
                    title={
                      <Space wrap>
                        <Text strong>{trace.metric_display_name || trace.metric_name}</Text>
                        <Tag color={metricNeedsLLM(trace) ? 'default' : 'green'}>
                          {metricTypeLabel(trace.metric_type)}
                        </Tag>
                        {trace.parsed_result?.score !== undefined && (
                          <Tag color={trace.parsed_result?.score == null ? 'red' : 'blue'}>
                            score: {String(trace.parsed_result?.score)}
                          </Tag>
                        )}
                      </Space>
                    }
                  >
                    <Space direction="vertical" size={12} style={{ width: '100%' }}>
                      {trace.error && <Alert type="error" showIcon message={trace.error} />}
                      {trace.warnings?.length > 0 && (
                        <Alert type="warning" showIcon message="Prompt/字段风险" description={trace.warnings.join('；')} />
                      )}
                      <Text strong>完整 Judge Prompt</Text>
                      {trace.prompt_messages ? renderJsonBlock(trace.prompt_messages) : <Text type="secondary">该指标不需要 Judge LLM Prompt</Text>}
                      <Text strong>Judge 原始返回</Text>
                      {trace.judge_raw_response ? renderJsonBlock(trace.judge_raw_response) : <Text type="secondary">无模型原始返回</Text>}
                      <Text strong>解析结果</Text>
                      {renderJsonBlock(trace.parsed_result)}
                    </Space>
                  </Card>
                ))}
              </Space>
            </Card>

            <Card size="small" title="4. 指标汇总">
              {renderJsonBlock(debugResult.metric_scores)}
            </Card>
          </Space>
        )}
      </Modal>

      {consoleTaskId !== null && (
        <div style={{ marginTop: 16 }}>
          <div
            style={{
              background: '#1e1e1e',
              borderRadius: '8px 8px 0 0',
              padding: '8px 16px',
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center',
            }}
          >
            <Space>
              <CodeOutlined style={{ color: '#4ec9b0' }} />
              <Text style={{ color: '#ccc', fontSize: 13 }}>
                评测日志 — 任务 #{consoleTaskId}
              </Text>
              <Tag
                color={
                  consoleStatus === 'running' ? 'orange' :
                  consoleStatus === 'completed' ? 'green' :
                  consoleStatus === 'failed' ? 'red' : 'blue'
                }
                style={{ fontSize: 11 }}
              >
                {statusLabelMap[consoleStatus] || consoleStatus}
              </Tag>
            </Space>
            <Button
              type="text"
              size="small"
              icon={<CloseOutlined style={{ color: '#999' }} />}
              onClick={closeConsole}
            />
          </div>
          <div
            ref={consoleBoxRef}
            onScroll={() => {
              const el = consoleBoxRef.current;
              if (!el) return;
              const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
              userScrolledUp.current = !atBottom;
            }}
            style={{
              background: '#1e1e1e',
              borderRadius: '0 0 8px 8px',
              padding: '12px 16px',
              height: 360,
              overflowY: 'auto',
              fontFamily: "'JetBrains Mono', 'Fira Code', 'Consolas', monospace",
              fontSize: 13,
              lineHeight: 1.7,
              color: '#d4d4d4',
              whiteSpace: 'pre-wrap',
              wordBreak: 'break-word',
            }}
          >
            {consoleLogs ? consoleLogs.split('\n').map((line, i) => {
              let color = '#d4d4d4';
              if (line.includes('✓')) color = '#4ec9b0';
              else if (line.includes('✗')) color = '#f44747';
              else if (line.includes('⚠')) color = '#dcdcaa';
              else if (line.includes('══')) color = '#569cd6';
              else if (line.includes('──')) color = '#808080';
              else if (line.includes('▸')) color = '#9cdcfe';
              return (
                <div key={i} style={{ color, minHeight: 20 }}>
                  {line}
                </div>
              );
            }) : (
              <div style={{ color: '#808080' }}>等待日志输出...</div>
            )}
            <div ref={consoleEndRef} />
          </div>
        </div>
      )}
    </Spin>
  );
};

export default EvaluationPage;
