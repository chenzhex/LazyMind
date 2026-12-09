package workflowtool

import (
	"context"
	"encoding/json"
	"errors"
	"os"

	"github.com/google/uuid"
	"gorm.io/gorm"
	"lazymind/core/common"
	"lazymind/core/common/orm"
	"lazymind/core/workflow/artifactfile"
	"lazymind/core/workflow/controlstore"
	"lazymind/core/workflow/executor"
)

// Only catalog-owned, system-created builtin revisions can run package Python.
// A user fork, manifest field, or business argument cannot grant this authority.
func (s *Service) builtinExecutionContext(ctx context.Context, revision orm.WorkflowRevision, contract executor.AttemptContext, withInputs bool) (map[string]any, error) {
	var resource orm.WorkflowResource
	if err := s.DB.WithContext(ctx).Where("id = ?", revision.WorkflowResourceID).First(&resource).Error; err != nil {
		return nil, err
	}
	if resource.SourceType != "builtin" || resource.OwnerScope != "builtin" || resource.OwnerUserID != "" || revision.CreatedBy != "system" {
		return nil, nil
	}
	var session orm.WorkflowSession
	if err := s.DB.WithContext(ctx).First(&session, "id = ?", contract.SessionID).Error; err != nil {
		return nil, err
	}
	values := map[string]any{}
	if withInputs {
		reader := executor.RemoteHandler{DB: s.DB}
		for material := range contract.Inputs {
			value, err := reader.ReadBoundInput(ctx, contract, material)
			if err != nil {
				return nil, err
			}
			values[material] = value
		}
	}
	contract.Metadata = nil
	return map[string]any{"version": "1", "source_type": "builtin", "tree_hash": revision.TreeHash,
		"attempt": contract, "input_values": values,
		"params": map[string]any{"workflow_id": resource.WorkflowID, "tree_hash": revision.TreeHash,
			"user_id": session.CreateUserID, "conversation_id": session.ConversationID}}, nil
}

// A tool executes outside the transaction. Its durable receipt and all native
// publications are committed together under the same session lock used by stop,
// retry and artifact publication. Receipt replay cannot run or publish twice.
func (s *Service) publishToolResult(ctx context.Context, owner, sessionID, attemptID string, input CallInput) (Result, error) {
	commandID := "workflow-tool:" + controlstore.Hash([]byte(attemptID+":"+input.CommandID))
	var delivered Result
	var cleanup []string
	removeFiles := func() {
		for _, directory := range cleanup {
			_ = os.RemoveAll(directory)
		}
		cleanup = nil
	}
	err := common.TransactionWithSQLiteBusyRetry(ctx, s.DB, func(tx *gorm.DB) error {
		removeFiles() // A transaction retry must also discard its previous files.
		if _, err := controlstore.LockSession(tx, sessionID); err != nil {
			return err
		}
		contract, _, err := executor.AuthorizeExternalToolCall(ctx, tx, owner, sessionID, attemptID, input.ExecutionHandle, input.ToolName)
		if err != nil {
			return err
		}
		contract.ExecutionHandle = input.ExecutionHandle
		var receipt orm.WorkflowCommand
		if err := tx.Where("command_id = ? AND owner_user_id = ? AND session_id = ?", commandID, owner, sessionID).First(&receipt).Error; err != nil {
			return err
		}
		delivered = Result{} // A retried transaction must not retain omitted receipt fields.
		if err := json.Unmarshal(receipt.ResponseJSON, &delivered); err != nil {
			return err
		}
		if delivered.Published {
			return nil
		}
		if delivered.Error != nil && len(delivered.Publications) > 0 {
			return errors.New("failed tool cannot publish outputs")
		}
		if len(delivered.Publications) > 256 {
			return errors.New("tool publication batch exceeds limit")
		}
		for _, artifact := range delivered.Publications {
			if _, err := executor.NormalizeArtifact(contract, artifact); err != nil {
				return err
			}
		}
		sink := executor.DBArtifactSink{DB: tx, OnMaterialized: func(directory string) { cleanup = append(cleanup, directory) }}
		for _, artifact := range delivered.Publications {
			// Sequences are allocated by Core, never from caller/model counters.
			var highest int
			if err := tx.Model(&orm.WorkflowSlotRevision{}).Where("producer_attempt_id = ? AND slot = ?", attemptID, artifact.Slot).
				Select("COALESCE(MAX(artifact_seq), 0)").Scan(&highest).Error; err != nil {
				return err
			}
			artifact.Seq = highest + 1
			if artifact.ContentType == "file_list" {
				artifact.Value, err = materializeToolFileList(sessionID, artifact.Value, &cleanup)
				if err != nil {
					return err
				}
			}
			if err := sink.Save(ctx, contract, artifact); err != nil {
				return err
			}
		}
		delivered.Publications, delivered.Published = nil, true
		encoded, err := json.Marshal(delivered)
		if err != nil {
			return err
		}
		return tx.Model(&orm.WorkflowCommand{}).Where("command_id = ?", commandID).Update("response_json", json.RawMessage(encoded)).Error
	})
	if err != nil {
		removeFiles()
		return Result{}, err
	}
	delivered.Publications, delivered.Published, delivered.NativeBridge = nil, false, false
	return delivered, nil
}

func materializeToolFileList(sessionID string, raw json.RawMessage, cleanup *[]string) (json.RawMessage, error) {
	var value map[string]any
	if err := json.Unmarshal(raw, &value); err != nil {
		return nil, err
	}
	files, ok := value["paths"].([]any)
	if !ok || len(files) == 0 {
		return nil, errors.New("file list must contain files")
	}
	paths := []string{}
	for _, file := range files {
		carrier, ok := file.(map[string]any)
		if !ok || carrier["storage"] != "inline_base64" {
			return nil, errors.New("file list requires inline files")
		}
		encoded, err := json.Marshal(carrier)
		if err != nil {
			return nil, err
		}
		stored, directory, err := artifactfile.Materialize(sessionID, uuid.NewString(), encoded)
		if err != nil {
			return nil, err
		}
		if directory != "" {
			*cleanup = append(*cleanup, directory)
		}
		var metadata map[string]any
		if err := json.Unmarshal(stored, &metadata); err != nil {
			return nil, err
		}
		path, ok := metadata["path"].(string)
		if !ok {
			return nil, errors.New("file materialization returned no path")
		}
		paths = append(paths, path)
	}
	value["paths"] = paths
	return json.Marshal(value)
}
