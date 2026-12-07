package api

import (
	"context"

	"github.com/jackc/pgx/v5"
)

// One place writes every document decision, whoever makes it: a person on the
// dashboard or an agent. So a decision always does the same things: the
// document's status, a line in its history, and the surveyor's task on the phone.
//
// Decisions:
//   approved  the document is fine; any open fix task closes
//   rejected  the surveyor gets a task with the message (red dot on the phone)
//   pending   same as rejected, for "needs something more"
//   unsure    agents only: the document stays New for a person, with the agent's
//             note; nothing goes to the surveyor
//
// When a person decides on a document an agent decided, the agent's decision is
// kept (agent_prev) so the dashboard can show "Changed from the KYC agent's
// decision".

type decider struct {
	userID string // a person on the dashboard, or "" for an agent
	label  string // shown on the surveyor's task: "Asha K, Admin" or "KYC agent"
	agent  string // "" for a person, or the agent: "kyc"
}

var agentLabels = map[string]string{"kyc": "KYC agent"}

func agentDecider(agent string) decider {
	return decider{label: agentLabels[agent], agent: agent}
}

type docDecision struct {
	doc      string
	decision string // approved | rejected | pending | unsure (agents only)
	message  string // to the surveyor, for rejected and pending
	note     string // an agent's reason, shown to reviewers
}

// applyDocDecisions writes the decisions inside tx and returns the documents
// that became a task for the surveyor.
func applyDocDecisions(ctx context.Context, tx pgx.Tx, farmerID, surveyorID string, by decider, decs []docDecision) ([]string, error) {
	tasks := []string{} // never null in JSON: the page lists them
	for _, d := range decs {
		msg := d.message
		if d.decision == "approved" || d.decision == "unsure" {
			msg = "" // nothing goes to the surveyor
		}
		status, event := d.decision, d.decision
		if d.decision == "unsure" {
			status, event = "new", "checked"
		}
		var userID any
		if by.userID != "" {
			userID = by.userID
		}
		if by.agent == "" {
			if _, err := tx.Exec(ctx, `
				INSERT INTO farmer_docs(farmer_id, doc, status, message, reviewer_id, updated_at) VALUES ($1,$2,$3,$4,$5,now())
				ON CONFLICT (farmer_id, doc) DO UPDATE SET status=EXCLUDED.status, message=EXCLUDED.message, reviewer_id=EXCLUDED.reviewer_id, updated_at=now(),
					agent_prev = CASE WHEN farmer_docs.agent <> '' THEN CASE farmer_docs.status WHEN 'new' THEN 'unsure' ELSE farmer_docs.status END ELSE farmer_docs.agent_prev END,
					agent_prev_by = CASE WHEN farmer_docs.agent <> '' THEN farmer_docs.agent ELSE farmer_docs.agent_prev_by END,
					agent = ''`,
				farmerID, d.doc, status, msg, userID); err != nil {
				return nil, err
			}
		} else {
			if _, err := tx.Exec(ctx, `
				INSERT INTO farmer_docs(farmer_id, doc, status, message, reviewer_id, agent, agent_note, updated_at) VALUES ($1,$2,$3,$4,NULL,$5,$6,now())
				ON CONFLICT (farmer_id, doc) DO UPDATE SET status=EXCLUDED.status, message=EXCLUDED.message, reviewer_id=NULL,
					agent=EXCLUDED.agent, agent_note=EXCLUDED.agent_note, agent_prev='', agent_prev_by='', updated_at=now()`,
				farmerID, d.doc, status, msg, by.agent, d.note); err != nil {
				return nil, err
			}
		}
		histMsg := msg
		if by.agent != "" && msg == "" {
			histMsg = d.note
		}
		if _, err := tx.Exec(ctx, `INSERT INTO doc_events(farmer_id, doc, event, message, user_id, agent) VALUES ($1,$2,$3,$4,$5,$6)`,
			farmerID, d.doc, event, histMsg, userID, by.agent); err != nil {
			return nil, err
		}
		kind := "fix_" + d.doc
		switch d.decision {
		case "unsure":
			continue
		case "approved":
			if _, err := tx.Exec(ctx, `UPDATE action_items SET status='done', done_at=now() WHERE farmer_id=$1 AND kind=$2 AND status='open'`, farmerID, kind); err != nil {
				return nil, err
			}
			continue
		}
		// Only the surveyor who onboarded this farmer gets the task.
		if _, err := tx.Exec(ctx, `
			INSERT INTO action_items(surveyor_id, farmer_id, kind, note, doc, reviewer_name, decision, updated_at)
			VALUES ($1,$2,$3,$4,$5,$6,$7,now())
			ON CONFLICT (farmer_id, kind) WHERE status = 'open'
			DO UPDATE SET note=EXCLUDED.note, reviewer_name=EXCLUDED.reviewer_name, decision=EXCLUDED.decision, updated_at=now(), surveyor_id=EXCLUDED.surveyor_id`,
			surveyorID, farmerID, kind, msg, d.doc, by.label, d.decision); err != nil {
			return nil, err
		}
		tasks = append(tasks, d.doc)
	}
	return tasks, nil
}
